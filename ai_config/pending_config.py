"""SessionStart checks only committed changes since the last local apply or push."""

import contextlib
import hashlib
import os
import re
import stat
import subprocess
import time
from pathlib import Path

from . import applied_state, paths
from .frontmatter import sanitize_skill_frontmatter
from .fsops import is_excluded
from .safety import is_reparse_point

# 平常只花幾十毫秒;上限要留給剛開機的磁碟和 Windows,那裡光啟動一次 git 就要約 0.1 秒,
# 訂太緊會在最需要提醒的機器上永遠逾時、一聲不響
_BUDGET = 1.5


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _git(deadline: float, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(applied_state.SCRIPT_DIR), *args],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        capture_output=True, check=True, timeout=_remaining(deadline),
    ).stdout.decode("utf-8")


def _contents(deadline: float, repo_paths: "set[str]") -> dict[str, bytes]:
    """What these files hold at HEAD, read by one git process however many there are."""
    if not repo_paths:
        return {}
    asked = sorted(repo_paths)
    out = subprocess.run(
        ["git", "-C", str(applied_state.SCRIPT_DIR), "cat-file", "--batch"],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        input="".join(f"HEAD:{path}\n" for path in asked).encode("utf-8"),
        capture_output=True, check=True, timeout=_remaining(deadline),
    ).stdout
    found, at = {}, 0
    for path in asked:
        end = out.index(b"\n", at)
        header = out[at:end]
        at = end + 1
        if header.endswith(b" missing"):
            continue
        size = int(header.rsplit(b" ", 1)[1])
        found[path] = out[at:at + size]
        at += size + 1
    return found


# Codex 與 agy 的設定大半是從 claude/ 轉過去的(tools/codex.py、tools/agy.py 的 stage_projection);
# 只看它們自己的資料夾,落後十幾個技能也不會提醒。這裡要跟著 stage_projection 改,
# tests/test_applied_state.py 會拿兩邊比對。
_SINGLE_FILES = {"codex": ("claude/CLAUDE.md", "AGENTS.md"), "agy": ("claude/mcp.json", "mcp_config.json")}
_AGENTS = "claude/agents/"
# push 只從這兩個工具收集這個檔,推完就算對齊;其餘都只有 apply 會寫到本機
_GATHERED = {"codex": "codex/config.toml", "agy": "agy/settings.json"}


def _skill_sources(tool: str) -> tuple[str, ...]:
    """Where a tool's skills come from; the first one that has a skill supplies all of it."""
    return (f"claude/shared/{tool}/", "claude/shared/both/", "claude/skills/", f"{tool}/skills/", _AGENTS)


def _scopes(tool: str, projected: bool) -> list[str]:
    if not projected:
        return [_GATHERED.get(tool, f"{tool}/")]
    scopes = [f"{tool}/", _SINGLE_FILES[tool][0], *_skill_sources(tool)]
    return [*scopes, "claude/rules/"] if tool == "codex" else scopes


def _covers(tool: str, projected: bool, path: str) -> bool:
    if tool in _GATHERED:
        return projected != (path == _GATHERED[tool])
    return path.startswith(f"{tool}/")


def _deployed(tool: str, path: str) -> "Path | None":
    """What this repository file becomes in the tool's home; None when it does not go there."""
    own, _, name = path.partition("/")
    if own == tool:
        return Path(name) if name else None
    shared, single = _SINGLE_FILES[tool]
    if path == shared:
        return Path(single)
    if tool == "codex" and path.startswith("claude/rules/"):
        return Path(path.removeprefix("claude/"))
    for source in _skill_sources(tool):
        if not path.startswith(source):
            continue
        skill, _, inside = path.removeprefix(source).partition("/")
        if source == _AGENTS:
            return Path("skills", skill.removesuffix(".md"), "SKILL.md") if (
                not inside and skill.endswith(".md")) else None
        if not inside or skill.startswith(".") or is_excluded(inside):
            return None
        return Path("skills", skill, inside)
    return None


def _supplier(tool: str, relative: Path, path: str, deleted: bool) -> "str | None":
    """The repository file apply would write here now; None when it would leave nothing."""
    root = applied_state.SCRIPT_DIR
    name = relative.as_posix()
    if tool in _SINGLE_FILES:
        shared, single = _SINGLE_FILES[tool]
        if relative.parts[0] == "skills" and len(relative.parts) > 2:
            skill, inside = relative.parts[1], Path(*relative.parts[2:]).as_posix()
            for source in _skill_sources(tool):
                if source == _AGENTS:
                    found = f"{source}{skill}.md"
                    return found if inside == "SKILL.md" and (root / found).is_file() else None
                if (root / source / skill).is_dir():
                    found = f"{source}{skill}/{inside}"
                    return found if (root / found).is_file() else None
        fallback = shared if name == single else (
            f"claude/{name}" if tool == "codex" and name.startswith("rules/") else "")
        if fallback:
            return next((found for found in (f"{tool}/{name}", fallback) if (root / found).is_file()), None)
    return None if deleted else path


def _is_document(tool: str, relative: Path) -> bool:
    """Whether apply rewrites this file's front matter for the tool instead of copying it."""
    return tool in _SINGLE_FILES and len(relative.parts) == 3 and (
        relative.parts[0] == "skills" and relative.name == "SKILL.md"
    )


def _different(tool: str, relative: Path, blob: str, wanted: "bytes | None", deadline: float) -> bool:
    """Whether the live file is not ``wanted`` or, when that is None, not the object ``blob``.

    An empty ``blob`` means apply would leave no file here.
    """
    if not relative.parts or relative.anchor or ".." in relative.parts or relative.name == ".gitkeep":
        return False
    if tool == "herdr":
        from . import herdr

        name = relative.as_posix()
        live = herdr.discover(timeout=_remaining(deadline))
        if not live or name not in (herdr.CONFIG, herdr.MANIFEST):
            return False
        target = live.config if name == herdr.CONFIG else live.registry
    else:
        from .apply_consent import _live_path

        target = _live_path(tool, relative)
    absent = wanted is None and not blob
    try:
        if is_reparse_point(target):
            return False
        info = target.stat()
        if not stat.S_ISREG(info.st_mode):
            return False
        if absent:
            return True
        if wanted is not None:
            return target.read_bytes() != wanted
        # 比對 HEAD 的物件,不把資料庫裡尚未提交的改動算進去。
        algorithm = "sha1" if len(blob) == 40 else "sha256"
        digest = hashlib.new(algorithm, f"blob {info.st_size}\0".encode(), usedforsecurity=False)
        with target.open("rb") as stream:
            while chunk := stream.read(65536):
                _remaining(deadline)
                digest.update(chunk)
        return digest.hexdigest() != blob
    except FileNotFoundError:
        return not absent


def _changed(deadline: float, base: str, tools: "list[tuple[str, bool]]") -> dict[str, str]:
    """The commits after ``base`` that touch a file this machine does not have yet."""
    every = sorted({scope for tool, projected in tools for scope in _scopes(tool, projected)})

    def diff() -> str:
        return _git(deadline, "diff", "--raw", "--no-abbrev", "--no-renames", "-z", base, "HEAD", "--", *every)

    raw = diff()
    if not raw:
        return {}
    # 夜間的 rebase 會改寫還沒推上去的 commit;從共同祖先算起,反正每個檔都還會跟本機比對
    shared = _git(deadline, "merge-base", base, "HEAD").strip()
    if shared != base:
        base = shared
        raw = diff()
    fields = iter(raw.rstrip("\0").split("\0"))
    landing, contents = [], set()
    for metadata, path in zip(fields, fields, strict=True):
        blob = metadata.split()[3]
        blob = blob if blob.strip("0") else ""  # 全是 0 表示這個檔在 HEAD 被刪了
        for tool, projected in tools:
            if not _covers(tool, projected, path):
                continue
            relative = _deployed(tool, path)
            if relative is None or not relative.parts:
                continue
            supplier = _supplier(tool, relative, path, not blob)
            landing.append((path, blob if supplier == path else "", tool, relative, supplier))
            if supplier and (supplier != path or _is_document(tool, relative)):
                contents.add(supplier)
    held = _contents(deadline, contents)
    changed: set[str] = set()
    for path, blob, tool, relative, supplier in landing:
        _remaining(deadline)
        if path in changed:
            continue
        wanted = held.get(supplier) if supplier else None
        if wanted is not None and _is_document(tool, relative):
            try:
                wanted = sanitize_skill_frontmatter(wanted.decode("utf-8"), relative.parts[1]).encode("utf-8")
            except ValueError:
                changed.add(path)  # apply 也會停在這個檔,要讓使用者去跑才看得到錯誤
                continue
        if _different(tool, relative, blob, wanted, deadline):
            changed.add(path)
    if not changed:
        return {}
    log = _git(deadline, "log", "--format=%x00%H %cs", "--name-only", "--no-renames",
               "-z", f"{base}..HEAD", "--", *every)
    commits = {}
    for entry in log.strip("\0").split("\0\0"):
        header, _, names = entry.partition("\0")
        if changed.intersection(names.removeprefix("\n").split("\0")):
            commit, date = header.split()
            commits[commit] = date
    return commits


def pending() -> dict[str, str]:
    deadline = time.monotonic() + _BUDGET
    groups: dict[str, list[tuple[str, bool]]] = {}
    for projected, recorded in ((False, applied_state.recorded_commits()), (True, applied_state.projected_commits())):
        for tool, base in recorded.items():
            groups.setdefault(base, []).append((tool, projected))

    commits: dict[str, str] = {}
    for base, tools in groups.items():
        if not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", base):
            continue
        here = [(tool, projected) for tool, projected in tools if tool == "herdr" or paths.tool_home(tool).is_dir()]
        if here:
            # 一組算不出來(紀錄的 commit 已經不在了),其他工具照樣要提醒
            with contextlib.suppress(subprocess.CalledProcessError):
                commits.update(_changed(deadline, base, here))
    _remaining(deadline)
    return commits
