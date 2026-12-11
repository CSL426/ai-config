"""Merge unsaved note edits with incoming commits instead of refusing the sync.

Notes are append-mostly: two machines insert a row at the top of the same
table, or add an entry to the same journal. git refuses to fast-forward
over an unsaved edit to a file the remote also changed, and the nightly
rebase aborts on its autostash, so one unsaved line stopped every sync on
that machine until a person stepped in (three machines, 2026-12-10/11).

What happens instead, for unsaved edits under memory/ that overlap the
incoming commits:

1. The local bytes are written to a journal inside .git before anything
   is touched, then those notes are put back to HEAD.
2. The caller fast-forwards or rebases as usual.
3. Each note is merged three ways (base: the old HEAD, ours: the journal,
   theirs: the new HEAD) with git's union merge, which keeps both sides'
   lines. The result stays an unsaved edit, so the next memory push
   reviews and sends it like any other.

A note union cannot merge (the remote deleted or moved it, it is binary,
or it is not markdown: a unioned TOML or JSON would be silently broken)
keeps the remote version in place and gets this machine's version saved
next to it as a conflict copy, which the next push uploads and every
session start reports until a person merges it.

The journal is the only state. Whatever interrupts a run, the next sync
reads it and finishes the job, and when it cannot tell whether a note
already holds the local lines it writes a conflict copy: a duplicate is
acceptable, a lost line is not.

The union attribute lives in .git/info/attributes, not in a committed
.gitattributes: it then never syncs (a root file would sit outside every
push scope), takes precedence over anything a remote commit could add,
and also covers the rebase of committed notes and a hand-run
`git pull --rebase`.
"""

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .console import log_error, log_info, log_warn
from .identical_incoming import printable
from .memory_paths import is_conflict_copy
from .paths import ENTRYPOINT, MEMORY_DIR_NAME, SCRIPT_DIR
from .schedule_table import host_name

__all__ = ["is_conflict_copy"]

UNION_LINE = f"{MEMORY_DIR_NAME}/**/*.md merge=union"
_UNION_COMMENT = "# acg:兩台都改過的筆記合併時保留兩邊的行(只在這台,不同步)"
_JOURNAL = "acg-note-merge"
_MANIFEST = "manifest.json"


def _git(root: Path, *args: str, timeout: float = 120) -> "subprocess.CompletedProcess[bytes] | None":
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, check=False, timeout=timeout,
            # 路徑可能來自遠端:當成字面路徑,* ? [ 不會波及別的檔案
            env={**os.environ, "GIT_LITERAL_PATHSPECS": "1", "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _ok(result: "subprocess.CompletedProcess[bytes] | None") -> bool:
    return result is not None and result.returncode == 0


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def _git_path(root: Path, name: str) -> "Path | None":
    result = _git(root, "rev-parse", "--git-path", name)
    if result is None or result.returncode != 0:
        return None
    path = Path(_text(result.stdout).strip())
    return path if path.is_absolute() else root / path


def journal_dir(root: "Path | None" = None) -> Path:
    root = root or SCRIPT_DIR
    return _git_path(root, _JOURNAL) or root / ".git" / _JOURNAL


def ensure_union_attributes(root: "Path | None" = None) -> bool:
    """Make git merge markdown notes with union; True when the line was added."""
    root = root or SCRIPT_DIR
    path = _git_path(root, "info/attributes")
    if path is None:
        return False
    try:
        current = path.read_text(encoding="utf-8", errors="surrogateescape") if path.is_file() else ""
        if UNION_LINE in (line.strip() for line in current.splitlines()):
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        joiner = "" if not current or current.endswith("\n") else "\n"
        with path.open("a", encoding="utf-8", errors="surrogateescape", newline="\n") as handle:
            handle.write(f"{joiner}{_UNION_COMMENT}\n{UNION_LINE}\n")
        return True
    except OSError:
        return False


def conflict_copies(root: "Path | None" = None) -> list[str]:
    """Conflict copies still in the notebook, as repository paths; read fresh each time.

    Listed through git, like held notes: only what syncs counts, and the
    ignored local journal (links, junctions on Windows) is never walked.
    """
    root = root or SCRIPT_DIR
    listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                  "--", MEMORY_DIR_NAME, timeout=30)
    if not _ok(listed) or listed is None:
        return []
    paths = {_text(path) for path in listed.stdout.split(b"\0") if path}
    return sorted(
        path for path in paths
        if is_conflict_copy(path.rsplit("/", 1)[-1]) and (root / path).is_file()
    )


@dataclass
class Settled:
    merged: list = field(default_factory=list)
    copies: list = field(default_factory=list)  # (原路徑, 衝突副本)
    kept_remote: list = field(default_factory=list)
    restored: list = field(default_factory=list)
    stuck: list = field(default_factory=list)


# ─── set aside ───────────────────────────────────────────────


def _status_paths(root: Path) -> "list[str] | None":
    status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", MEMORY_DIR_NAME)
    if not _ok(status):
        return None
    assert status is not None
    paths = []
    entries = iter(_text(status.stdout).split("\0"))
    for entry in entries:
        if len(entry) < 4:
            continue
        paths.append(entry[3:])
        if entry[0] in "RC":
            original = next(entries, "")
            if original:
                paths.append(original)
    return paths


def _overlapping(root: Path, target: str) -> "list[str] | None":
    """Unsaved notes the incoming commits also change."""
    dirty = _status_paths(root)
    incoming = _git(root, "diff", "--name-only", "--no-renames", "-z", "HEAD", target)
    if dirty is None or not _ok(incoming):
        return None
    assert incoming is not None
    changed = {_text(path) for path in incoming.stdout.split(b"\0") if path}
    prefix = f"{MEMORY_DIR_NAME}/"
    paths = []
    for path in dict.fromkeys(dirty):
        if not path.startswith(prefix) or path not in changed:
            continue
        target_path = root / path
        if target_path.is_symlink() or (target_path.exists() and not target_path.is_file()):
            continue  # 不是一般檔案就不碰,讓 git 照舊拒絕
        present, theirs = _in_tree(root, target, path)
        try:
            local = target_path.read_bytes() if target_path.is_file() else None
        except OSError:
            continue  # 讀不到就不碰它,讓 git 照舊判斷
        if (local is None and not present) or (local is not None and _same(local, theirs)):
            continue  # 兩邊改得一模一樣:交給 identical_incoming,它會說是哪幾份
        paths.append(path)
    return paths


def _in_tree(root: Path, rev: str, path: str) -> "tuple[bool, bytes | None]":
    """Whether `rev` has `path`, and its bytes when it is a plain file."""
    listed = _git(root, "ls-tree", "-z", rev, "--", path)
    if not _ok(listed):
        return False, None
    assert listed is not None
    for record in listed.stdout.split(b"\0"):
        meta, _, name = record.partition(b"\t")
        parts = meta.split()
        if _text(name) != path or len(parts) != 3:
            continue
        if parts[1] != b"blob" or parts[0] not in (b"100644", b"100755"):
            return True, None
        blob = _git(root, "cat-file", "blob", _text(parts[2]))
        return True, (blob.stdout if _ok(blob) and blob is not None else None)
    return False, None


def _reset_path(root: Path, path: str, in_head: bool) -> None:
    """Put one note back to HEAD (or remove it when HEAD has none)."""
    if in_head:
        if not _ok(_git(root, "checkout", "HEAD", "--", path)):
            raise OSError(f"git checkout {path} failed")
        return
    _git(root, "rm", "--cached", "-q", "--ignore-unmatch", "--", path)
    (root / path).unlink(missing_ok=True)


def _save_manifest(journal: Path, manifest: dict) -> None:
    temporary = journal / f"{_MANIFEST}.tmp"
    temporary.write_text(json.dumps(manifest), encoding="utf-8")
    os.replace(temporary, journal / _MANIFEST)


def _cleanup_after_error(root: Path) -> None:
    """An error mid-way: put every note back as it was."""
    report(settle(root))


def set_aside(root: Path, target: str) -> bool:
    """Journal and reset the unsaved notes `target` also changes; True if any were.

    Call settle() after the fast-forward or rebase, whether it worked or
    not: with HEAD unmoved it simply puts the notes back.
    """
    ensure_union_attributes(root)
    recover(root)
    journal = journal_dir(root)
    if journal.exists():
        return False  # 上次的還沒收好,先不疊一層
    head = _git(root, "rev-parse", "--verify", "HEAD")
    paths = _overlapping(root, target)
    if not paths or not _ok(head):
        return False
    assert head is not None
    base = _text(head.stdout).strip()
    entries = []
    try:
        journal.mkdir(parents=True)
        for index, path in enumerate(paths):
            source = root / path
            entry: dict = {"path": path, "local": None, "mode": None,
                           "in_head": _in_tree(root, base, path)[0]}
            if source.is_file():
                (journal / str(index)).write_bytes(source.read_bytes())
                entry["local"] = str(index)
                entry["mode"] = source.stat().st_mode & 0o7777
            entries.append(entry)
        # 清單最後才寫:有清單就代表每一份本機內容都已經在這裡
        _save_manifest(journal, {"base": base, "entries": entries})
    except OSError:
        shutil.rmtree(journal, ignore_errors=True)
        return False
    try:
        for entry in entries:
            source = root / entry["path"]
            saved = (journal / entry["local"]).read_bytes() if entry["local"] else None
            now = source.read_bytes() if source.is_file() else None
            if now != saved:
                raise OSError(f"{entry['path']} changed while being set aside")  # 記下之後又被寫過
            _reset_path(root, entry["path"], entry["in_head"])
    except OSError:
        _cleanup_after_error(root)
        return False
    except BaseException:
        _cleanup_after_error(root)
        raise
    return True


# ─── settle ──────────────────────────────────────────────────


def _normal(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _same(left: "bytes | None", right: "bytes | None") -> bool:
    if left is None or right is None:
        return left is right
    return left == right or _normal(left) == _normal(right)


def _worktree(target: Path) -> "tuple[str, bytes | None]":
    if target.is_symlink():
        return "other", None
    if not target.exists():
        return "absent", None
    if not target.is_file():
        return "other", None
    try:
        return "file", target.read_bytes()
    except OSError:
        return "other", None


def _write_atomic(target: Path, data: bytes, mode: "int | None" = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.acg-tmp")
    temporary.write_bytes(data)
    if target.is_file():
        mode = target.stat().st_mode & 0o7777
    if mode is not None:
        os.chmod(temporary, mode)
    os.replace(temporary, target)


def _union(local: bytes, base: "bytes | None", theirs: bytes) -> "bytes | None":
    """git's union merge of three versions; None when git cannot (binary input)."""
    crlf = b"\r\n" in local
    with tempfile.TemporaryDirectory(prefix="acg-merge-") as folder:
        names = []
        for name, data in (("ours", local), ("base", base or b""), ("theirs", theirs)):
            path = Path(folder) / name
            # 三份都換成 LF 再比:Windows 的工作區是 CRLF、版本庫是 LF,直接比每一行都不同
            path.write_bytes(_normal(data))
            names.append(str(path))
        try:
            merged = subprocess.run(
                ["git", "merge-file", "--union", "-p", *names],
                capture_output=True, check=False, timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return None
    if merged.returncode != 0:
        return None
    return merged.stdout.replace(b"\n", b"\r\n") if crlf else merged.stdout


def _unionable(path: str, *versions: "bytes | None") -> bool:
    return path.lower().endswith(".md") and not any(b"\0" in v for v in versions if v)


def _copy_path(root: Path, path: str) -> Path:
    original = root / path
    suffix = original.suffix if original.suffix and len(original.suffix) <= 10 else ""
    stem = original.name[: -len(suffix)] if suffix else original.name
    # 只留 ASCII:memory_paths.is_conflict_copy 只認 ASCII 主機名,中文主機名的副本會被當成一般筆記
    host = "".join(
        c if (c.isascii() and c.isalnum()) or c in "-_" else "-" for c in host_name()
    ).strip("-") or "host"
    stamp = datetime.now().strftime("%Y%m%d")
    for count in range(1, 1000):
        extra = "" if count == 1 else f"-{count}"
        candidate = original.with_name(f"{stem}.conflict-{host}-{stamp}{extra}{suffix}")
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    raise OSError(f"no free conflict-copy name next to {path}")


def _save_copy(root: Path, path: str, local: bytes, mode: "int | None", done: Settled) -> None:
    copy = _copy_path(root, path)
    _write_atomic(copy, local, mode)
    done.copies.append((path, copy.relative_to(root).as_posix()))


def _lines_kept(local: bytes, current: bytes) -> bool:
    have = set(_normal(current).split(b"\n"))
    return all(line in have for line in _normal(local).split(b"\n"))


def _settle_one(root: Path, base: str, head: str, entry: dict, local: "bytes | None", done: Settled) -> None:
    path = entry["path"]
    target = root / path
    mode = entry.get("mode")
    kind, current = _worktree(target)
    if (local is None and kind == "absent") or (local is not None and current == local):
        return  # 已經是本機的版本
    _, base_blob = _in_tree(root, base, path)
    if head == base:
        # 沒有接上(被拒絕、逾時、被打斷):工作區還是被清掉的樣子就放回本機版本
        if kind != "other" and _same(current, base_blob if entry.get("in_head") else None):
            if local is None:
                target.unlink(missing_ok=True)
            else:
                _write_atomic(target, local, mode)
            done.restored.append(path)
        elif local is not None:
            _save_copy(root, path, local, mode, done)
        return
    present, theirs = _in_tree(root, head, path)
    if kind == "other" or not _same(current, theirs if present else None):
        # 接上之後這份又被寫過(上次合併寫完才被打斷,或有人改了):看得出本機每一行都在才算數
        if local is not None and not (current is not None and _lines_kept(local, current)):
            _save_copy(root, path, local, mode, done)
        return
    if local is None:
        if present and _same(theirs, base_blob):
            target.unlink(missing_ok=True)  # 遠端沒改它,本機的刪除照舊
        elif present:
            done.kept_remote.append(path)
        return
    if not present:
        _save_copy(root, path, local, mode, done)  # 遠端刪掉或搬走了
        return
    if theirs is not None and _same(local, theirs):
        _write_atomic(target, local)
        return
    merged = _union(local, base_blob, theirs) if theirs is not None and _unionable(
        path, local, base_blob, theirs) else None
    if merged is None:
        _save_copy(root, path, local, mode, done)
        return
    if _worktree(target) != (kind, current):
        _save_copy(root, path, local, mode, done)  # 合併時又被寫過:不蓋掉它
        return
    _write_atomic(target, merged)
    done.merged.append(path)


def _operation_in_progress(root: Path) -> bool:
    for marker in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        path = _git_path(root, marker)
        if path is None or path.exists():
            return True
    return False


def settle(root: "Path | None" = None) -> Settled:
    """Finish what set_aside started: merge the journaled notes into the current tree."""
    root = root or SCRIPT_DIR
    done = Settled()
    journal = journal_dir(root)
    if not journal.is_dir():
        return done
    manifest_path = journal / _MANIFEST
    if not manifest_path.is_file():
        # 清單沒寫完就停了:那時還沒有動到任何筆記
        shutil.rmtree(journal, ignore_errors=True)
        return done
    if _operation_in_progress(root):
        return done  # 合併或 rebase 做到一半,先讓人或 git 收完
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        base = str(manifest["base"])
        entries = list(manifest["entries"])
    except (OSError, ValueError, KeyError, TypeError):
        done.stuck.append(str(journal))
        return done
    head_result = _git(root, "rev-parse", "--verify", "HEAD")
    if not _ok(head_result) or head_result is None:
        done.stuck.extend(entry.get("path", "?") for entry in entries)
        return done
    head = _text(head_result.stdout).strip()
    remaining = list(entries)
    for entry in entries:
        try:
            local = (journal / entry["local"]).read_bytes() if entry.get("local") else None
            _settle_one(root, base, head, entry, local, done)
        except OSError:
            done.stuck.append(entry["path"])
            continue
        remaining.remove(entry)
        _save_manifest(journal, {"base": base, "entries": remaining})
    if not remaining:
        shutil.rmtree(journal, ignore_errors=True)
    return done


def report(done: Settled) -> None:
    if done.merged:
        log_info(f"有 {len(done.merged)} 則筆記這台和遠端都改過,已自動合併(兩邊的行都保留,尚未保存):")
        for path in done.merged:
            print(f"  {printable(path)}")
    if done.kept_remote:
        log_info("這台刪掉、遠端又改過的筆記,保留遠端的版本:")
        for path in done.kept_remote:
            print(f"  {printable(path)}")
    if done.copies:
        log_warn(
            f"有 {len(done.copies)} 則筆記無法自動合併:原位是遠端的版本,這台的版本另存成衝突副本,"
            f"下次 {ENTRYPOINT} memory push 會一起上傳。請人工合併後刪掉副本:"
        )
        for path, copy in done.copies:
            print(f"  {printable(path)} → {printable(copy)}")
    if done.stuck:
        log_error(f"有 {len(done.stuck)} 則筆記的本機版本沒能放回,原封不動留在 {journal_dir()}:")
        for path in done.stuck:
            print(f"  {printable(path)}")


def recover(root: "Path | None" = None) -> None:
    """Finish a run that was interrupted; nothing to do (and no git call) otherwise."""
    root = root or SCRIPT_DIR
    candidate = root / ".git" / _JOURNAL
    if (root / ".git").is_dir() and not candidate.exists():
        return
    report(settle(root))
