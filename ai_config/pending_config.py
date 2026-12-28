"""SessionStart checks only committed changes since the last local apply or push."""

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


def _blobs(deadline: float, ids: "set[str]") -> dict[str, bytes]:
    """The content of these objects, read by one git process however many there are."""
    if not ids:
        return {}
    out = subprocess.run(
        ["git", "-C", str(applied_state.SCRIPT_DIR), "cat-file", "--batch"],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        input="".join(f"{blob}\n" for blob in ids).encode(),
        capture_output=True, check=True, timeout=_remaining(deadline),
    ).stdout
    found, at = {}, 0
    while at < len(out):
        end = out.index(b"\n", at)
        blob, _kind, size = out[at:end].decode().split()
        at = end + 1 + int(size)
        found[blob] = out[end + 1:at]
        at += 1
    return found


# Codex 與 agy 的設定大半是從 claude/ 轉過去的(tools/codex.py、tools/agy.py 的 stage_projection);
# 只看它們自己的資料夾,落後十幾個技能也不會提醒。這裡要跟著 stage_projection 改,
# tests/test_applied_state.py 會拿兩邊比對。
def _skill_sources(tool: str) -> tuple[str, ...]:
    """Where a tool's skills come from; the first one that has a skill supplies all of it."""
    return (f"claude/shared/{tool}/", "claude/shared/both/", "claude/skills/", f"{tool}/skills/", "claude/agents/")


_SINGLE_FILES = {"codex": ("claude/CLAUDE.md", "AGENTS.md"), "agy": ("claude/mcp.json", "mcp_config.json")}


def _scopes(tool: str) -> list[str]:
    if tool not in _SINGLE_FILES:
        return [f"{tool}/"]
    scopes = [f"{tool}/", _SINGLE_FILES[tool][0], *_skill_sources(tool)]
    return [*scopes, "claude/rules/"] if tool == "codex" else scopes


def _deployed(tool: str, path: str) -> "Path | None":
    """What this repository file becomes in the tool's home; None when it does not go there."""
    root = applied_state.SCRIPT_DIR
    if tool in _SINGLE_FILES:
        shared, name = _SINGLE_FILES[tool]
        if path == shared:
            return None if (root / tool / name).is_file() else Path(name)
        if tool == "codex" and path.startswith("claude/rules/"):
            inside = path.removeprefix("claude/")
            return None if (root / tool / inside).is_file() else Path(inside)
        sources = _skill_sources(tool)
        for index, source in enumerate(sources):
            if not path.startswith(source):
                continue
            skill, _, inside = path.removeprefix(source).partition("/")
            if source == "claude/agents/":
                if inside or not skill.endswith(".md"):
                    return None
                skill, inside = skill.removesuffix(".md"), "SKILL.md"
            if not inside or skill.startswith(".") or is_excluded(inside):
                return None
            if any((root / other / skill).is_dir() for other in sources[:index]):
                return None
            return Path("skills", skill, inside)
    own, _, name = path.partition("/")
    return Path(name) if own == tool and name else None


def _is_document(tool: str, relative: Path) -> bool:
    """Whether apply rewrites this file's front matter for the tool instead of copying it."""
    return tool in _SINGLE_FILES and len(relative.parts) == 3 and (
        relative.parts[0] == "skills" and relative.name == "SKILL.md"
    )


def _different(tool: str, relative: Path, blob: str, content: "bytes | None", deadline: float) -> bool:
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
    deleted = not blob.strip("0")
    try:
        if is_reparse_point(target):
            return False
        info = target.stat()
        if not stat.S_ISREG(info.st_mode):
            return False
        if deleted:
            return True
        if content is not None:
            wanted = sanitize_skill_frontmatter(content.decode("utf-8"), relative.parts[1])
            return target.read_bytes() != wanted.encode("utf-8")
        # 比對 HEAD 的物件,不把資料庫裡尚未提交的改動算進去。
        algorithm = "sha1" if len(blob) == 40 else "sha256"
        digest = hashlib.new(algorithm, f"blob {info.st_size}\0".encode(), usedforsecurity=False)
        with target.open("rb") as stream:
            while chunk := stream.read(65536):
                _remaining(deadline)
                digest.update(chunk)
        return digest.hexdigest() != blob
    except FileNotFoundError:
        return not deleted


def pending() -> dict[str, str]:
    deadline = time.monotonic() + _BUDGET
    groups: dict[str, list[str]] = {}
    for tool, base in applied_state.recorded_commits().items():
        if not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", base):
            continue
        if tool == "herdr" or paths.tool_home(tool).is_dir():
            groups.setdefault(base, []).append(tool)

    commits = {}
    for base, tools in groups.items():
        scopes = sorted({scope for tool in tools for scope in _scopes(tool)})
        raw = _git(deadline, "diff", "--raw", "--no-abbrev", "--no-renames", "-z",
                   base, "HEAD", "--", *scopes)
        if not raw:
            continue
        _git(deadline, "merge-base", "--is-ancestor", base, "HEAD")
        fields = iter(raw.rstrip("\0").split("\0"))
        landing = [
            (path, metadata.split()[3], tool, relative)
            for metadata, path in zip(fields, fields, strict=True)
            for tool in tools if (relative := _deployed(tool, path)) is not None
        ]
        documents = _blobs(deadline, {
            blob for _, blob, tool, relative in landing if blob.strip("0") and _is_document(tool, relative)
        })
        changed: set[str] = set()
        for path, blob, tool, relative in landing:
            _remaining(deadline)
            content = documents.get(blob) if _is_document(tool, relative) else None
            if path not in changed and _different(tool, relative, blob, content, deadline):
                changed.add(path)
        if not changed:
            continue
        log = _git(deadline, "log", "--format=%x00%H %cs", "--name-only", "--no-renames",
                   "-z", f"{base}..HEAD", "--", *scopes)
        for entry in log.strip("\0").split("\0\0"):
            header, _, names = entry.partition("\0")
            if changed.intersection(names.removeprefix("\n").split("\0")):
                commit, date = header.split()
                commits[commit] = date
    _remaining(deadline)
    return commits
