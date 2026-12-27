"""SessionStart checks only committed changes since the last local apply or push."""

import hashlib
import os
import re
import stat
import subprocess
import time
from pathlib import Path

from . import applied_state, paths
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


def _different(path: str, blob: str, deadline: float) -> bool:
    tool, _, name = path.partition("/")
    relative = Path(name)
    if not relative.parts or relative.anchor or ".." in relative.parts or relative.name == ".gitkeep":
        return False
    if tool == "herdr":
        from . import herdr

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
            groups.setdefault(base, []).append(tool + "/")

    commits = {}
    for base, scopes in groups.items():
        raw = _git(deadline, "diff", "--raw", "--no-abbrev", "--no-renames", "-z",
                   base, "HEAD", "--", *scopes)
        if not raw:
            continue
        _git(deadline, "merge-base", "--is-ancestor", base, "HEAD")
        fields = iter(raw.rstrip("\0").split("\0"))
        changed = set()
        for metadata, path in zip(fields, fields, strict=True):
            _remaining(deadline)
            if _different(path, metadata.split()[3], deadline):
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
