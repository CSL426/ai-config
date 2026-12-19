"""Skills Claude Code syncs from the user's claude.ai account.

Claude Code downloads the skills enabled on the claude.ai account into
skills/synced/<bucket>/ and lists them in that bucket's manifest.json (seen
with Claude Code 2.1.353 on 2026-12-19; the layout is not documented). When
one of the repository's skills is also uploaded to claude.ai, Claude Code
loads it twice: the local copy takes the bare name and the synced copy needs
its full name. apply leaves such a skill out of Claude's projection, so the
account's copy is the one Claude Code uses. Codex and agy never see claude.ai
skills, so they keep getting the repository's copy.

Only skills the user put on the account count. Anthropic's own skills
(source "anthropic", "anthropic-example") are left alone, because a
repository skill that happens to share a name with one of them is a
different skill.

Anything unexpected (no folder, sync switched off, an unreadable or
malformed manifest, a skill listed but not downloaded) counts as "not
synced", which is how apply behaved before: install everything.
"""

import json
import os
import tempfile
from pathlib import Path
from typing import TypeGuard

from . import paths
from .console import log_warn
from .safety import is_reparse_point

SYNCED_DIR_NAME = "synced"
_BUCKET_MARKER_PREFIX = ".bucket-"
_ANTHROPIC_SOURCE_PREFIX = "anthropic"


def _plain_name(name: object) -> TypeGuard[str]:
    return (
        isinstance(name, str)
        and bool(name)
        and Path(name).name == name
        and name not in (".", "..")
        and "\\" not in name
        and not name.startswith(".")
    )


def _sync_setting(settings: "Path | None") -> "bool | None":
    if settings is None:
        return None
    try:
        document = json.loads(settings.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    value = document.get("syncClaudeAiSkills") if isinstance(document, dict) else None
    return value if isinstance(value, bool) else None


def _sync_switched_off(claude_home: Path, repo_settings: "Path | None") -> bool:
    """syncClaudeAiSkills: false leaves whatever is on disk stale.

    The repository's settings.json replaces the live value when apply
    merges it, so a value there is the one Claude Code runs with next.
    """
    effective = _sync_setting(repo_settings)
    if effective is None:
        effective = _sync_setting(claude_home / "settings.json")
    return effective is False


def _buckets(synced: Path) -> list[Path]:
    """The account folders to read; the marked ones when Claude Code marks any.

    Claude Code puts an empty .bucket-<name> beside the folder it is using.
    A folder left from another account has no marker and is skipped then.
    """
    folders = [
        entry
        for entry in sorted(synced.iterdir())
        if _plain_name(entry.name) and entry.is_dir() and not is_reparse_point(entry)
    ]
    marked = {
        entry.name[len(_BUCKET_MARKER_PREFIX):]
        for entry in synced.iterdir()
        if entry.name.startswith(_BUCKET_MARKER_PREFIX)
    }
    if marked:
        folders = [folder for folder in folders if folder.name in marked]
    return folders


def _bucket_skill_names(bucket: Path) -> "set[str] | None":
    """None when the manifest is there but not in the shape this was written for."""
    manifest = bucket / "manifest.json"
    if is_reparse_point(manifest):
        return None
    # 第一次同步還沒寫完時沒有 manifest,那時也還沒有技能可以用
    if not manifest.is_file():
        return set()
    try:
        document = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or not isinstance(document.get("skills"), list):
        return None
    names = set()
    for entry in document["skills"]:
        if not isinstance(entry, dict):
            return None
        name = entry.get("name")
        source = entry.get("source")
        if not isinstance(source, str) or not _plain_name(name):
            return None
        if source.startswith(_ANTHROPIC_SOURCE_PREFIX):
            continue
        skill = bucket / name
        # 列在 manifest 但還沒下載完的,Claude Code 還載不到
        if is_reparse_point(skill) or not (skill / "SKILL.md").is_file():
            continue
        names.add(name)
    return names


def synced_skill_names(
    claude_home: "Path | None" = None, *, repo_settings: "Path | None" = None,
) -> frozenset[str]:
    """Names of the user's own skills Claude Code has synced from claude.ai."""
    home = paths.CLAUDE_HOME if claude_home is None else claude_home
    synced = home / "skills" / SYNCED_DIR_NAME
    if (
        not synced.is_dir()
        or is_reparse_point(synced)
        or _sync_switched_off(home, repo_settings)
    ):
        return frozenset()
    try:
        buckets = _buckets(synced)
    except OSError as exc:
        log_warn(f"claude.ai 同步的技能資料夾讀不到,這次照常安裝全部技能: {exc}")
        return frozenset()
    names: set[str] = set()
    for bucket in buckets:
        found = _bucket_skill_names(bucket)
        if found is None:
            log_warn(
                f"claude.ai 同步的技能清單讀不懂,這次照常安裝全部技能: "
                f"{paths.tilde(bucket / 'manifest.json')}"
            )
            return frozenset()
        names |= found
    return frozenset(names)


def shadowed_repo_skills(repo_skills: Path, claude_home: "Path | None" = None) -> list[str]:
    """Repository skills whose Claude copy claude.ai sync already provides.

    repo_skills is <data>/claude/skills; its sibling settings.json is what
    apply is about to write, so its sync switch is the one that counts.
    """
    if not repo_skills.is_dir():
        return []
    synced = synced_skill_names(
        claude_home, repo_settings=repo_skills.parent / "settings.json",
    )
    if not synced:
        return []
    return sorted(
        entry.name for entry in repo_skills.iterdir()
        if entry.is_dir() and entry.name in synced
    )


def _record_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME", "")
    # 相對路徑會跟著目前目錄跑,apply 和 init 在不同目錄就讀到不同檔
    if not base or not os.path.isabs(base):
        base = str(paths.HOME / ".local" / "state")
    return Path(base) / "acg" / "claude-synced-skills.json"


def _repo_key() -> str:
    # 同一個家目錄可以有好幾份資料庫,記錄只屬於寫下它的那一份
    return str(paths.SCRIPT_DIR.resolve())


def recorded_left_out() -> frozenset[str]:
    """Skills the last apply left out of Claude because claude.ai had them.

    init reads this: once claude.ai drops a skill, live has neither copy
    until the next apply, and without the record init would read that as
    the user deleting it and remove it from the repository.
    """
    record = _record_path()
    if is_reparse_point(record):
        return frozenset()
    try:
        document = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    if not isinstance(document, dict) or document.get("repo") != _repo_key():
        return frozenset()
    names = document.get("left_out")
    if not isinstance(names, list):
        return frozenset()
    return frozenset(name for name in names if _plain_name(name))


def record_left_out(names: "list[str]") -> None:
    """Replace the record; a failure warns, since the apply itself already happened."""
    target = _record_path()
    temporary: Path | None = None
    try:
        if is_reparse_point(target) or is_reparse_point(target.parent):
            raise OSError("refusing a link at the state path")
        if not names:
            target.unlink(missing_ok=True)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"repo": _repo_key(), "left_out": sorted(names)}, ensure_ascii=False, indent=2,
        ) + "\n"
        # 先寫暫存檔再換名:中途被打斷也不會留下半個檔案,讓 init 以為沒有記錄
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="\n", dir=target.parent,
            prefix=f".{target.name}.", suffix=".tmp", delete=False,
        ) as handle:
            handle.write(payload)
            temporary = Path(handle.name)
        os.replace(temporary, target)
        temporary = None
    except OSError as exc:
        log_warn(
            f"記不下哪些技能留給 claude.ai({paths.tilde(target)}: {exc});"
            "下次 apply 前先別跑 init claude"
        )
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
