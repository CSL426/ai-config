"""Which data-repository commit this machine's live configuration matches.

A push gathers the live configuration into the repository. On a machine
that has not applied the latest configuration, that gather writes the
machine's older copy over settings another machine pushed since: on one
machine a push all nearly reverted a day of skill fixes. Each apply and
push records the commit the live configuration now matches; a later push
asks before gathering over commits made after it.
"""

import json
import os
import subprocess
from pathlib import Path

from .console import log_info, log_warn
from .paths import ALL_TOOLS, HOME, SCRIPT_DIR

_CONFIG_SCOPES = (*ALL_TOOLS, "herdr")


def state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(HOME / ".local" / "state")
    return Path(base) / "acg" / "applied.json"


def _git(*args: str) -> "str | None":
    try:
        done = subprocess.run(
            ["git", "-C", str(SCRIPT_DIR), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _load() -> dict:
    try:
        value = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _repo_key() -> str:
    # 換過資料庫的機器,舊庫的 commit 對新庫沒有意義
    return str(SCRIPT_DIR.resolve())


# Codex 與 agy 的技能、規則只有 apply 會寫到本機;push 只收集 config.toml／settings.json,
# 所以「apply 寫的部分對齊到哪」要分開記,不然 push all 一次,落後就再也看不出來
_PROJECTED = "projected:"
_PROJECTED_TOOLS = ("codex", "agy")


def record(tools: "list[str]", *, applied: bool = False) -> None:
    """Remember that these tools' live configuration matches HEAD now.

    ``applied`` is for an apply, which also wrote the skills and rules of
    Codex and agy. A push does not gather those, so it leaves that part.
    """
    head = (_git("rev-parse", "HEAD") or "").strip()
    tools = [tool for tool in tools if tool in _CONFIG_SCOPES]
    if not head or not tools:
        return
    state = _load()
    entry = state.get(_repo_key())
    entry = entry if isinstance(entry, dict) else {}
    for tool in _PROJECTED_TOOLS:
        if tool in tools and (applied or entry.get(tool)):
            entry[_PROJECTED + tool] = head if applied else entry.get(_PROJECTED + tool) or entry[tool]
    entry.update(dict.fromkeys(tools, head))
    state[_repo_key()] = entry
    try:
        path = state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass  # 記不下來只是少一層保護,不能讓 apply/push 失敗


def has_record() -> bool:
    """Whether this machine ever applied or pushed this data repository."""
    entry = _load().get(_repo_key())
    return isinstance(entry, dict) and any(entry.get(tool) for tool in _CONFIG_SCOPES)


def repo_has_config(data_dir: Path) -> bool:
    """Whether any tool has saved configuration; an empty folder or .gitkeep is not."""
    for tool in _CONFIG_SCOPES:
        root = data_dir / tool
        if root.is_dir() and any(
            item.is_file() and item.name != ".gitkeep" for item in root.rglob("*")
        ):
            return True
    return False




def recorded_commits() -> dict[str, str]:
    entry = _load().get(_repo_key())
    if not isinstance(entry, dict):
        return {}
    return {tool: commit for tool, commit in entry.items()
            if tool in _CONFIG_SCOPES and isinstance(commit, str) and commit}


def projected_commits() -> dict[str, str]:
    """For Codex and agy, the commit whose skills, rules and the like the last apply wrote."""
    entry = _load().get(_repo_key())
    if not isinstance(entry, dict):
        return {}
    found = {tool: entry.get(_PROJECTED + tool) or entry.get(tool) for tool in _PROJECTED_TOOLS}
    return {tool: commit for tool, commit in found.items() if isinstance(commit, str) and commit}


def _recorded_commit(tool: str) -> "str | None":
    return recorded_commits().get(tool)


def _z_list(*args: str) -> "list[str] | None":
    out = _git(*args)
    return None if out is None else [item for item in out.split("\0") if item]


def _dirty_paths(tool: str) -> "set[str] | None":
    entries = _z_list("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", f"{tool}/")
    return None if entries is None else {entry[3:] for entry in entries if len(entry) > 3}


def _blob(revision: str, path: str) -> "str | None":
    out = _git("rev-parse", "--verify", "-q", f"{revision}:{path}")
    return out.strip() if out else None


def _worktree_blob(path: str) -> "str | None":
    if not (SCRIPT_DIR / path).is_file():
        return None
    out = _git("hash-object", "--", path)
    return out.strip() if out else None


def _set_aside(path: str, stamp: str) -> Path:
    """Keep this machine's copy of a file both machines changed; nothing is lost.

    Raises when it cannot: a copy that was not saved must not be replaced.
    """
    from .paths import BACKUP_BASE
    from .safety import assert_root_not_reparse, assert_safe_write_target

    source = SCRIPT_DIR / path
    root = BACKUP_BASE / "push-kept-repo" / stamp
    target = root / path
    assert_root_not_reparse(BACKUP_BASE, "backup root")
    # 備份可能含設定裡的敏感值;資料夾只給自己讀
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for parent in reversed(target.parents):
        if parent == root or root in parent.parents:
            assert_safe_write_target(parent / "_")
            parent.mkdir(exist_ok=True, mode=0o700)
    assert_safe_write_target(target)
    target.write_bytes(source.read_bytes())
    os.chmod(target, 0o600)
    return target


class UnknownBase(Exception):
    """The commit this machine last matched is gone from the repository's history."""


def keep_newer_repo_files(tools: "list[str]", overwrite: bool = False) -> "list[tuple[str, str]]":
    """After a gather, put back every file another machine changed since this one synced.

    A machine that never applied an update gathers its older copy, and a
    push used to commit that over the update; the question it asked named
    commits, not files, and a yes reverted a skill fix (2026-11-13). Now
    it is decided per file: a file the repository changed since this
    machine last matched it keeps the repository's version. If this
    machine changed it too, its copy is set aside under the backup root
    and the user is told. ``--overwrite-newer`` keeps this machine's copy.
    Returns (path, "stale" | "both") for every file put back. Raises
    UnknownBase when the recorded commit cannot be compared (history
    rewritten): guessing would push the older copy again.
    """
    from datetime import datetime

    # 微秒:同一秒推兩次,後一份不能蓋掉前一份
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d-%H%M%S-%f")
    kept: list[tuple[str, str]] = []
    for tool in tools:
        recorded = _recorded_commit(tool)
        if not recorded:
            continue  # 從沒 apply/push 過:無從判斷,不擋
        # --no-renames:改名只列新路徑的話,這台收回來的舊路徑會被當成新增而復活
        changed = _z_list(
            "diff", "--name-only", "--no-renames", "-z", recorded, "HEAD", "--", f"{tool}/"
        )
        dirty = _dirty_paths(tool)
        if changed is None or dirty is None:
            if overwrite:
                continue
            raise UnknownBase(f"{tool}:找不到這台上次同步的版本({recorded[:7]}),無法逐檔比對")
        for path in sorted(set(changed) & dirty):
            here, before = _worktree_blob(path), _blob(recorded, path)
            kind = "stale" if here == before else "both"
            if overwrite:
                log_warn(f"--overwrite-newer:{path} 用這台的版本蓋過資料庫較新的版本")
                continue
            # 任何一步失敗都要停下整次推送:留著舊檔繼續推,就是把舊版蓋回去
            saved = None
            try:
                if kind == "both" and here is not None:
                    saved = _set_aside(path, stamp)
                if _blob("HEAD", path):
                    # :(literal):檔名裡的 * ? [ 不能被當成萬用字元,去動到別的檔
                    if _git("checkout", "HEAD", "--", f":(literal){path}") is None:
                        raise OSError("git checkout failed")
                else:
                    (SCRIPT_DIR / path).unlink()
            except (OSError, RuntimeError) as exc:
                raise UnknownBase(f"{path}:無法保留資料庫的版本({exc})") from exc
            kept.append((path, kind))
            if kind == "stale":
                log_info(f"{path}:這台還沒套用別台的更新,保留資料庫的版本(之後 apply 會更新這台)")
            elif here is None:
                log_warn(f"{path}:這台刪掉了、別台又改過,保留資料庫的版本")
            else:
                log_warn(f"{path}:這台和別台都改過,保留資料庫的版本;這台的版本存到 {saved}")
    return kept
