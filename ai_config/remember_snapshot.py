"""Build the local Remember marketplace from a pinned upstream commit."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import memory_paths
from .review import strip_extended_prefix
from .safety import is_reparse_point

REPOSITORY = "Digital-Process-Tools/claude-remember"
COMMIT = "00a4f1ee596bd3c5f6c2f11cecbb10ad3e9fea16"  # v0.47.0
MARKETPLACE = "remember-dev"
PLUGIN = "remember"
_DIGEST_NAME = re.compile(r"[0-9a-f]{64}")
_MIGRATED_COMMANDS = Path(".codex-plugin") / "migrated-command-skills"


@dataclass(frozen=True)
class Snapshot:
    path: Path
    version: str
    digest: str


def _git(*args: str) -> None:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("找不到 git，無法建立 Codex Remember 快照")
    local_variables = {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
    }
    env = {key: value for key, value in os.environ.items() if key not in local_variables}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ATTR_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1")
    result = subprocess.run(
        [git, "-c", f"core.attributesFile={os.devnull}", *args],
        env=env, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", errors="replace", check=False, timeout=120,
    )
    if result.returncode:
        raise RuntimeError(f"建立 Codex Remember 快照失敗：{result.stderr.strip() or result.returncode}")


def _extract(archive_path: Path, destination: Path) -> None:
    with tarfile.open(archive_path, mode="r:") as archive:
        for entry in archive:
            relative = PurePosixPath(entry.name)
            if relative.is_absolute() or not relative.parts or any(
                part.lower() in {"..", ".git"}
                or "\\" in part or ":" in part or part.endswith((".", " "))
                or PureWindowsPath(part).is_reserved()
                for part in relative.parts
            ):
                raise RuntimeError(f"Remember 快照包含不安全的路徑：{entry.name}")
            target = destination.joinpath(*relative.parts)
            if entry.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not entry.isfile():
                raise RuntimeError(f"Remember 快照包含不支援的項目：{entry.name}")
            data = archive.extractfile(entry)
            if data is None:
                raise RuntimeError(f"Remember 快照缺少檔案內容：{entry.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with data, target.open("xb") as out:
                shutil.copyfileobj(data, out)
            if os.name != "nt" and entry.mode & stat.S_IXUSR:
                target.chmod(target.stat().st_mode | stat.S_IXUSR)


def tree_digest(
    root: Path, *, installed: bool = False, migrated_commands: bool = False,
) -> str | None:
    """Compare path names, file contents and executability independently of mtimes."""
    if not root.is_dir() or is_reparse_point(root):
        return None
    digest = hashlib.sha256()
    pending = [root]
    while pending:
        path = pending.pop()
        if installed:
            if path.name in {"__pycache__", ".venv"} or path.name.endswith((".pyc", ".egg-info")):
                continue  # Codex also excludes these runtime artifacts from its trust check.
            if not migrated_commands and path.relative_to(root) == _MIGRATED_COMMANDS:
                continue  # Codex converts legacy commands into skills during installation.
        if is_reparse_point(path):
            return None
        name = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(name).to_bytes(8, "little"))
        digest.update(name)
        if path.is_dir():
            digest.update(b"D")
            pending.extend(sorted(path.iterdir(), key=lambda child: child.name, reverse=True))
        elif path.is_file():
            mode = path.stat().st_mode
            digest.update(b"X" if os.name != "nt" and mode & stat.S_IXUSR else b"F")
            with path.open("rb") as contents:
                digest.update(hashlib.file_digest(contents, "sha256").digest())
        else:
            return None
    return digest.hexdigest()


def _version(path: Path) -> str:
    market = json.loads((path / ".agents" / "plugins" / "marketplace.json").read_text(encoding="utf-8"))
    plugin = json.loads((path / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
    entries = market.get("plugins") if isinstance(market, dict) else None
    if not isinstance(entries, list) or not isinstance(plugin, dict):
        raise ValueError("Remember 快照的 marketplace 或 plugin manifest 格式不符")  # noqa: TRY004
    entry = next((item for item in entries if isinstance(item, dict) and item.get("name") == PLUGIN), {})
    source = entry.get("source", {})
    version = plugin.get("version", "")
    if (
        market.get("name") != MARKETPLACE or source != {"source": "local", "path": "./"}
        or plugin.get("name") != PLUGIN or not isinstance(version, str)
        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}(?:[-+][0-9A-Za-z.-]+)?", version)
    ):
        raise RuntimeError("Remember 快照的 marketplace 或 plugin manifest 格式不符")
    return version


def managed_source(root: Path, path: Path) -> bool:
    normalized = Path(strip_extended_prefix(str(path)))
    if not normalized.is_absolute() or _DIGEST_NAME.fullmatch(normalized.name) is None:
        return False
    left = os.path.normcase(os.path.abspath(normalized.parent))
    right = os.path.normcase(os.path.abspath(strip_extended_prefix(str(root))))
    return left == right


def installed_matches(path: Path, snapshot: Snapshot) -> bool:
    return not os.path.lexists(path / ".git") and tree_digest(
        path, installed=True, migrated_commands=(snapshot.path / _MIGRATED_COMMANDS).exists(),
    ) == snapshot.digest


def prepare(root: Path) -> Snapshot:
    """Reuse a verified snapshot, even across pins that yield identical files."""
    marker = root / "snapshot.json"
    memory_paths.assert_plain_path(marker, directory=False)
    if marker.is_file():
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
        except ValueError:
            record = None
        if isinstance(record, dict) and record.get("commit") == COMMIT:
            digest = record.get("digest")
            if isinstance(digest, str) and _DIGEST_NAME.fullmatch(digest):
                path = root / digest
                if tree_digest(path) == digest:
                    return Snapshot(path, _version(path), digest)

    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".build-", dir=root) as temporary:
        work = Path(temporary)
        repository, archive, staged = work / "git", work / "remember.tar", work / "snapshot"
        _git("init", "--bare", "--quiet", str(repository))
        _git("-C", str(repository), "fetch", "--quiet", "--no-tags", "--depth=1",
             f"https://github.com/{REPOSITORY}.git", COMMIT)
        _git("-C", str(repository), "archive", "--format=tar", "--output", str(archive), COMMIT)
        staged.mkdir()
        _extract(archive, staged)
        version = _version(staged)
        digest = tree_digest(staged)
        if digest is None:
            raise RuntimeError("無法驗證 Remember 快照內容")
        path = root / digest
        memory_paths.assert_plain_path(path, directory=True)
        if tree_digest(path) != digest:
            previous = work / "previous"
            if path.exists():
                path.rename(previous)
            try:
                staged.rename(path)
            except BaseException:
                if previous.exists() and not path.exists():
                    previous.rename(path)
                raise
        memory_paths._write_text_atomic(marker, json.dumps({"commit": COMMIT, "digest": digest}) + "\n")
    return Snapshot(path, version, digest)
