"""The remember plugin's per-project journal inside the shared notebook.

Where each project's journal lives, adopting it into the notebook and
releasing it back, and the <project>/.remember entry that points at it.
"""

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import memory_paths
from .links import _path_identity, _reparse_target, _try_create_junction
from .safety import is_reparse_point

REMEMBER_PLUGIN_CACHE = (
    memory_paths.CLAUDE_HOME
    / "plugins" / "cache" / "claude-plugins-official" / "remember"
)
JOURNAL_TEMPLATE = "~/.claude/shared-memory/journal/{slug}"
MIGRATED_NOTE = "MIGRATED-TO.txt"
# 日誌裡只有摘要值得跨機器;緩衝、鎖與 log 都是本機當下的狀態
JOURNAL_GITIGNORE = """logs/
tmp/
now.md
.*
!.gitignore
"""


def remember_installed() -> bool:
    return REMEMBER_PLUGIN_CACHE.is_dir()


def journal_config_state() -> tuple[str, str]:
    """ours / unset / other, plus the current value for other."""
    config = memory_paths._read_user_config()
    value = (config or {}).get("data_dir", "")
    if value == JOURNAL_TEMPLATE:
        return "ours", value
    if not value or value == ".remember":
        return "unset", value
    return "other", str(value)


def install_journal_config() -> tuple[bool, str]:
    """Point the remember plugin at the shared journal root; keep other keys."""
    state, value = journal_config_state()
    if state == "ours":
        return False, ""
    if state == "other":
        return False, value
    config = memory_paths._read_user_config() or {}
    config["data_dir"] = JOURNAL_TEMPLATE
    memory_paths._write_text_atomic(
        memory_paths.REMEMBER_USER_CONFIG,
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
    )
    return True, ""


def remove_journal_config() -> bool:
    state, _ = journal_config_state()
    if state != "ours":
        return False
    config = memory_paths._read_user_config() or {}
    config.pop("data_dir", None)
    if config:
        memory_paths._write_text_atomic(
            memory_paths.REMEMBER_USER_CONFIG,
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        )
    else:
        memory_paths._unlink_file(memory_paths.REMEMBER_USER_CONFIG)
    return True


def journal_link(root: Path) -> Path:
    return memory_paths.journal_root() / memory_paths.session_slug(root)


def project_journal_dir(key: memory_paths.ProjectKey) -> Path:
    return memory_paths.project_memory_dir(key) / memory_paths.JOURNAL_DIR_NAME


def ensure_journal_ignored() -> bool:
    """journal/<slug> links are per machine; only projects/<key>/journal syncs."""
    ignore = memory_paths.memory_dir() / ".gitignore"
    current = memory_paths._read_text(ignore)
    # 一定要錨定:沒有斜線開頭的 journal/ 會連 projects/<key>/journal/ 一起忽略
    rule = f"/{memory_paths.JOURNAL_DIR_NAME}/"
    lines = [line for line in current.splitlines() if line != f"{memory_paths.JOURNAL_DIR_NAME}/"]
    if rule in lines:
        return False
    lines.append(rule)
    memory_paths._write_text_atomic(ignore, "\n".join(lines) + "\n")
    return True


def _check_journal_tree(path: Path) -> None:
    """Reject links before moving anything, including links inside subfolders."""
    memory_paths.assert_plain_path(path, directory=True)
    if not path.exists():
        return
    for entry in path.iterdir():
        memory_paths.assert_plain_path(entry)
        if entry.is_dir():
            _check_journal_tree(entry)


def _journal_destination(destination: Path, name: str, origin: str) -> Path:
    candidate = destination / name
    suffix = 0
    while candidate.exists() or candidate.is_symlink() or is_reparse_point(candidate):
        suffix += 1
        extra = "" if suffix == 1 else f"-{suffix}"
        candidate = destination / f"{name}.from-{origin}{extra}"
    memory_paths.assert_plain_path(candidate)
    return candidate


# remember 自己的執行期目錄;journal 的 .gitignore 忽略的正是這兩個名字
RUNTIME_DIRS = ("logs", "tmp")


def journal_destination(destination: Path, entry: Path, origin: str, held: "Path | None") -> Path:
    """Where one moved entry lands; `held` is what already has its name there.

    remember's own logs/ and tmp/ go under the existing ones as from-<origin>.
    Renamed aside as logs.from-<origin> they fell outside the journal's
    .gitignore, and a migration on one machine left a month of plugin logs ready
    to be pushed with the notes.
    """
    if (
        entry.name in RUNTIME_DIRS and entry.is_dir()
        and held is not None and held.is_dir()
    ):
        return _journal_destination(destination / entry.name, f"from-{origin}", origin)
    return _journal_destination(destination, entry.name, origin)


class JournalRecoveryError(RuntimeError):
    recovery_required = True


def _journal_fingerprint(path: Path) -> str:
    """A content signature used to avoid undoing someone else's journal edit."""
    memory_paths._assert_tree(path)
    digest = hashlib.sha256()
    if not path.exists():
        return "missing"
    entries = [path, *sorted(path.rglob("*"))] if path.is_dir() else [path]
    for entry in entries:
        digest.update(str(entry.relative_to(path)).encode("utf-8"))
        digest.update(b"directory" if entry.is_dir() else b"file")
        if entry.is_file():
            digest.update(entry.read_bytes())
    return digest.hexdigest()


def _restore_journal_moves(moves: list[tuple[Path, Path, str]]) -> list[str]:
    errors: list[str] = []
    for source, destination, signature in reversed(moves):
        try:
            memory_paths.assert_plain_path(source)
            memory_paths.assert_plain_path(destination)
            if not destination.exists():
                continue
            if source.exists():
                # A failed cross-device copy can leave both copies. Keep both.
                errors.append(f"保留來源與搬移副本:{source} / {destination}")
                continue
            if _journal_fingerprint(destination) != signature:
                errors.append(f"日誌已被外部修改，保留於 {destination}")
                continue
            source.parent.mkdir(parents=True, exist_ok=True)
            try:
                destination.rename(source)
            except OSError:
                shutil.move(str(destination), str(source))
        except (OSError, RuntimeError) as exc:
            errors.append(f"資料保留於 {destination}:{exc}")
    return errors


def _move_contents(
    source: Path,
    destination: Path,
    *,
    include_metadata: bool = False,
    moves: list[tuple[Path, Path, str]] | None = None,
) -> int:
    """Preserve collisions and retain enough information to undo later failures."""
    _check_journal_tree(source)
    _check_journal_tree(destination)
    if (
        source == destination
        or source in destination.parents
        or destination in source.parents
    ):
        raise RuntimeError("日誌來源與目的地不能重疊")
    destination.mkdir(parents=True, exist_ok=True)
    own_moves = moves is None
    records = [] if moves is None else moves
    count = 0
    try:
        for entry in sorted(source.iterdir()):
            if not include_metadata and entry.name in (".gitignore", MIGRATED_NOTE):
                continue
            existing = destination / entry.name
            target = journal_destination(
                destination, entry, source.parent.name, existing if existing.exists() else None,
            )
            records.append((entry, target, _journal_fingerprint(entry)))
            shutil.move(str(entry), str(target))
            count += 1
    except (OSError, RuntimeError) as exc:
        if own_moves:
            errors = _restore_journal_moves(records)
            if errors:
                raise JournalRecoveryError("日誌搬移失敗;" + ";".join(errors)) from exc
        raise
    return count


def _create_journal_link(target: Path, link: Path) -> None:
    memory_paths.assert_plain_path(link)
    if memory_paths.NATIVE_WINDOWS:
        if not _try_create_junction(target, link):
            raise RuntimeError(f"無法建立 Junction:{link}")
    else:
        link.symlink_to(target)


UNSUPPORTED_LINK = (
    "這個磁碟不支援目錄連結(例如 Google Drive 的虛擬磁碟),專案裡不會有 .remember 入口;"
    "日誌照樣同步,在 ~/.claude/shared-memory/projects/ 底下"
)


def links_supported(directory: Path, target: Path) -> bool:
    """Whether a journal link can be made inside ``directory`` at all.

    Tried with a throwaway name first, so a disk that cannot hold one
    (a Google Drive G: drive has no junctions) is found out before the
    real .remember is moved aside.
    """
    import uuid

    probe = directory / f".remember.acg-probe-{uuid.uuid4().hex}"
    try:
        # 不走 _create_journal_link:它失敗時會印「改用複製」,在每則訊息的 hook 裡就是雜訊
        if memory_paths.NATIVE_WINDOWS:
            import _winapi

            _winapi.CreateJunction(str(target), str(probe))  # pyright: ignore[reportAttributeAccessIssue]  # Windows-only API
        else:
            probe.symlink_to(target)
    except (ImportError, OSError, RuntimeError, NotImplementedError):
        return False
    # 拿不掉的暫名連結只是多一個指向日誌的連結，不影響判斷
    with contextlib.suppress(OSError, RuntimeError):
        _remove_journal_link(probe, target)
    return True


def _remove_journal_link(link: Path, target: Path) -> None:
    memory_paths.assert_plain_path(link.parent, directory=True)
    if not (link.is_symlink() or is_reparse_point(link)):
        return
    if not _path_identity(_reparse_target(link), target):
        raise RuntimeError(f"日誌連結已指向別處:{link}")
    if link.is_symlink():
        link.unlink()
    else:
        os.rmdir(link)


def legacy_journal_dir(root: Path) -> "Path | None":
    """Where the plugin kept this project's journal before adopt, or None.

    At HOME the directory is the plugin's own config home, not a journal;
    the plugin itself refuses to migrate it, and so must we.
    """
    if root.resolve() == memory_paths.HOME.resolve():
        return None
    return root / ".remember"


def _is_legacy_journal(legacy: "Path | None") -> bool:
    """A plain .remember folder the plugin filled before adopt.

    A linked .remember is acg's own entry (or somebody else's link), never
    content to migrate.
    """
    if (
        legacy is None
        or not legacy.is_dir()
        or legacy.is_symlink()
        or is_reparse_point(legacy)
        or (legacy / MIGRATED_NOTE).is_file()
    ):
        return False
    # 空的(remember 先建好的殼)沒有東西要搬;寫搬移通知只會讓專案多一個沒追蹤的資料夾
    try:
        return any(child.name != ".gitignore" for child in legacy.iterdir())
    except OSError:
        # 讀不到就當作有東西:照舊走搬移，讓錯誤講出來，不要默默略過資料
        return True


def project_entry(root: Path) -> "Path | None":
    """The folder people open to read a project's journal.

    After adopt the data lives in the shared notebook, so the folder is a
    link to it; after release it links to the local journal instead. It
    is the same path the plugin used before acg, so nothing else changes.
    """
    return legacy_journal_dir(root)


def project_entry_state(root: Path, expected: Path) -> tuple[str, str]:
    """ok / missing / plain / stale / foreign / none, with a detail."""
    entry = project_entry(root)
    if entry is None:
        return "none", ""
    if entry.is_symlink() or is_reparse_point(entry):
        try:
            current = _reparse_target(entry)
        except RuntimeError as exc:
            return "foreign", str(exc)
        if _path_identity(current, expected):
            return "ok", ""
        # 指向本機日誌或共用日誌的另一邊:是 acg 自己建的,可以改指
        ours = (journal_link(root), project_journal_dir(memory_paths.project_key(root)))
        if any(_path_identity(current, candidate) for candidate in ours) or _other_key_journal(
            current, expected,
        ):
            return "stale", str(current)
        return "foreign", str(current)
    if entry.exists():
        return "plain", ""
    return "missing", ""


def _entry_leftovers(entry: Path) -> list[Path]:
    return [p for p in entry.iterdir() if p.name not in (".gitignore", MIGRATED_NOTE)]


def project_git_exclude(root: Path) -> "tuple[Path, str] | None":
    """The exclude file and its updated text, or None when nothing to do.

    A linked .remember would otherwise show up as untracked in the
    project's own git status; info/exclude is local and never committed.
    """
    ignored = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "-q", ".remember"],
        capture_output=True,
        check=False,
        timeout=10,
    )
    if ignored.returncode == 0:
        return None
    exclude = memory_paths._git_output(root, "rev-parse", "--git-path", "info/exclude")
    if not exclude:
        return None
    path = Path(exclude)
    if not path.is_absolute():
        path = root / path
    memory_paths.assert_plain_path(path, directory=False)
    current = memory_paths._read_text(path) if path.is_file() else ""
    if ".remember" in current.splitlines():
        return None
    body = current.rstrip("\n") + "\n" if current.strip() else ""
    return path, body + ".remember\n"


def point_project_entry(root: Path, target: Path) -> list[str]:
    """Make <project>/.remember show the journal at ``target``.

    Returns lines describing what changed; a foreign link is reported
    and left alone rather than replaced.
    """
    entry = project_entry(root)
    if entry is None:
        return []
    state, detail = project_entry_state(root, target)
    if state in ("none", "ok"):
        return []
    if state == "foreign":
        return [f"專案的 .remember 指向別處,未更動:{detail}"]
    if state == "plain":
        leftovers = _entry_leftovers(entry)
        if leftovers:
            names = ", ".join(p.name for p in leftovers[:5])
            raise RuntimeError(f".remember 仍有未搬移的內容:{names}")
    if not links_supported(entry.parent, target):
        lines = [UNSUPPORTED_LINK]
        # 入口建不起來，remember 自己建的 .remember 殼還是會出現在 git status
        try:
            exclude = project_git_exclude(root)
            if exclude is not None:
                exclude[0].parent.mkdir(parents=True, exist_ok=True)
                memory_paths._write_text_atomic(*exclude)
                lines.append("已寫入專案的 .git/info/exclude,git status 不會列出 .remember")
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            # 收編本身已經完成;排除規則只是讓 git status 乾淨
            lines.append(f"沒有寫入 .git/info/exclude:{exc}")
        return lines
    if state == "stale":
        _remove_journal_link(entry, Path(detail))
    elif state == "plain":
        for name in (".gitignore", MIGRATED_NOTE):
            (entry / name).unlink(missing_ok=True)
        os.rmdir(entry)
    _create_journal_link(target, entry)
    lines = [f"專案的 .remember -> {target}"]
    exclude = project_git_exclude(root)
    if exclude is not None:
        path, text = exclude
        path.parent.mkdir(parents=True, exist_ok=True)
        memory_paths._write_text_atomic(path, text)
        lines.append("已寫入專案的 .git/info/exclude,git status 不會列出 .remember")
    return lines


def _other_key_journal(current: Path, target: Path) -> bool:
    """``current`` is another key's journal inside this notebook's projects/.

    A project's key comes from its git remote when it has one, and from its
    directory name otherwise; adding a remote later changes the key, and
    the journal acg linked under the old name is then still ours to move.
    """
    if _path_identity(current, target):
        return False
    # 跟 preflight 同一種比法:Windows 的 junction 目標可能帶 \\?\ 前綴或不同大小寫,
    # 字串比對 relative_to 會失敗;改比「名稱是 journal、上兩層就是 projects/」
    projects = memory_paths.memory_dir() / memory_paths.PROJECTS_NAME
    return current.name.casefold() == memory_paths.JOURNAL_DIR_NAME and _path_identity(
        current.parent.parent, projects,
    )


def journal_state(root: Path) -> tuple[str, str]:
    """adopted / local / legacy / none / foreign for one project."""
    link = journal_link(root)
    key = memory_paths.project_key(root)
    target = project_journal_dir(key)
    if link.is_symlink() or is_reparse_point(link):
        try:
            current = _reparse_target(link)
        except OSError as exc:
            return "foreign", str(exc)
        if _path_identity(current, target):
            return "adopted", str(target)
        # 鍵值變了(後來才加 git 遠端):連結還指著舊鍵值的日誌,要搬到新的
        if key.stable and _other_key_journal(current, target):
            return "rekey", str(current)
        return "foreign", str(current)
    if link.is_dir():
        return "local", str(link)
    legacy = legacy_journal_dir(root)
    if _is_legacy_journal(legacy):
        return "legacy", str(legacy)
    return "none", ""


def adopt_journal(root: Path, *, old_journals: bool = True) -> list[str]:
    """Route this project's journal into projects/<key>/journal.

    Returns human-readable lines describing what moved. The plugin's own
    one-shot migration only fires when its target does not exist, so the
    legacy .remember content is moved here instead, the same way it does it.
    """
    state, detail = journal_state(root)
    key = memory_paths.project_key(root)
    target = project_journal_dir(key)
    if state == "adopted":
        # 已收編過:只補專案內的 .remember 入口(舊版搬完只留一張通知)
        return point_project_entry(root, target)
    if state == "rekey":
        return rekey_journal(root, Path(detail), target)
    if state == "foreign":
        raise RuntimeError(f"日誌連結已指向別處:{detail}")
    link = journal_link(root)
    lines: list[str] = []
    legacy = legacy_journal_dir(root)
    migrate_legacy = old_journals and _is_legacy_journal(legacy)
    _check_journal_tree(target)
    _check_journal_tree(link)
    if migrate_legacy and legacy is not None:
        _check_journal_tree(legacy)
    ignore = memory_paths.memory_dir() / ".gitignore"
    memory_paths.assert_plain_path(ignore, directory=False)
    moves: list[tuple[Path, Path, str]] = []
    originals: dict[Path, bytes | None] = {}
    written: dict[Path, bytes | None] = {}
    outer_observer = memory_paths.WRITE_OBSERVER.get()

    def observe(path: Path, content: bytes | None) -> None:
        written[path] = content
        if outer_observer is not None:
            outer_observer(path, content)

    def remember_file(path: Path) -> None:
        memory_paths.assert_plain_path(path, directory=False)
        originals[path] = path.read_bytes() if path.exists() else None

    observer_token = memory_paths.WRITE_OBSERVER.set(observe)
    try:
        target.mkdir(parents=True, exist_ok=True)
        if state == "local":
            moved = _move_contents(link, target, include_metadata=True, moves=moves)
            os.rmdir(link)
            lines.append(f"搬入 {moved} 項本機日誌")
        if migrate_legacy and legacy is not None:
            moved = _move_contents(legacy, target, moves=moves)
            lines.append(f"搬入 {moved} 項 .remember 日誌")

        target_ignore = target / ".gitignore"
        if (
            target_ignore.exists()
            and target_ignore.read_bytes() != JOURNAL_GITIGNORE.encode()
        ):
            backup = _journal_destination(target, ".gitignore", "journal")
            moves.append((target_ignore, backup, _journal_fingerprint(target_ignore)))
            shutil.move(str(target_ignore), str(backup))
        remember_file(target_ignore)
        memory_paths._write_text_atomic(target_ignore, JOURNAL_GITIGNORE)
        remember_file(ignore)
        ensure_journal_ignored()
        if migrate_legacy and legacy is not None:
            note = legacy / MIGRATED_NOTE
            remember_file(note)
            memory_paths._write_text_atomic(note, migrated_note(target))
        memory_paths.journal_root().mkdir(parents=True, exist_ok=True)
        _create_journal_link(target, link)
    except (OSError, RuntimeError) as exc:
        errors: list[str] = []
        try:
            _remove_journal_link(link, target)
        except (OSError, RuntimeError) as restore_exc:
            errors.append(str(restore_exc))
        for path, content in reversed(list(originals.items())):
            try:
                memory_paths.assert_plain_path(path, directory=False)
                current = path.read_bytes() if path.exists() else None
                if current == content:
                    continue
                if path not in written or current != written[path]:
                    raise RuntimeError("日誌 metadata 已被外部修改，保留目前內容")
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(content)
            except (OSError, RuntimeError) as restore_exc:
                errors.append(f"無法還原 {path}:{restore_exc}")
        errors.extend(_restore_journal_moves(moves))
        if state == "local":
            try:
                memory_paths.assert_plain_path(link, directory=True)
                link.mkdir(parents=True, exist_ok=True)
            except (OSError, RuntimeError) as restore_exc:
                errors.append(str(restore_exc))
        if errors:
            raise JournalRecoveryError("日誌收編失敗;" + ";".join(errors)) from exc
        raise
    finally:
        memory_paths.WRITE_OBSERVER.reset(observer_token)
    lines.append(f"連結 {link.name} -> {target}")
    # 收編已完成;專案入口是給人看的,建不起來只回報,不撤銷收編
    try:
        lines.extend(point_project_entry(root, target))
    except (OSError, RuntimeError) as exc:
        lines.append(f"專案的 .remember 入口未建立:{exc}")
    return lines


@dataclass
class KeyMerge:
    """What merging one project key's folder into another would do."""

    old: Path
    new: Path
    # journal/ 裡每一項:(原檔, 搬到哪);撞名的照日誌規則改名,兩份都留
    journal: list[tuple[Path, Path]] = field(default_factory=list)
    # 新鍵沒有同名的檔或資料夾,整個搬過去
    moves: list[tuple[Path, Path]] = field(default_factory=list)
    # 新鍵已有同名檔:留在舊鍵,等人合併
    kept: list[Path] = field(default_factory=list)

    @property
    def new_exists(self) -> bool:
        return self.new.is_dir()


def _key_folder(key: str) -> Path:
    if not key or memory_paths.sanitize_key(key) != key:
        raise ValueError(f"不是專案鍵:{key}")
    return memory_paths.memory_dir() / memory_paths.PROJECTS_NAME / key


def _plan_tree(source: Path, destination: Path, plan: KeyMerge) -> None:
    for entry in sorted(source.iterdir()):
        memory_paths.assert_plain_path(entry)
        target = destination / entry.name
        if source == plan.old and entry.name == memory_paths.JOURNAL_DIR_NAME and entry.is_dir():
            _check_journal_tree(entry)
            _check_journal_tree(target)
            for item in sorted(entry.iterdir()):
                if item.name in (".gitignore", MIGRATED_NOTE):
                    continue
                held = target / item.name
                plan.journal.append((item, journal_destination(
                    target, item, plan.old.name, held if held.exists() else None,
                )))
            continue
        memory_paths.assert_plain_path(target)
        if not (target.exists() or target.is_symlink()):
            if entry.is_dir():
                _check_journal_tree(entry)
            plan.moves.append((entry, target))
        elif entry.is_dir() and target.is_dir():
            _plan_tree(entry, target, plan)
        else:
            plan.kept.append(entry)


def plan_key_merge(old_key: str, new_key: str) -> KeyMerge:
    """Refuse links and odd names before anything moves; touch nothing."""
    old, new = _key_folder(old_key), _key_folder(new_key)
    memory_paths.assert_plain_path(old.parent, directory=True)
    memory_paths.assert_plain_path(old, directory=True)
    memory_paths.assert_plain_path(new, directory=True)
    if not old.is_dir():
        raise RuntimeError(f"projects/ 底下沒有 {old_key} 這個專案鍵")
    if old_key == new_key or (new.exists() and _path_identity(old, new)):
        raise RuntimeError("新舊專案鍵是同一個資料夾")
    plan = KeyMerge(old, new)
    _plan_tree(old, new, plan)
    return plan


def _prune_empty(folder: Path) -> None:
    """Remove the folders a merge emptied, deepest first; rmdir leaves any with files."""
    for item in sorted(folder.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if item.is_dir() and not item.is_symlink() and not is_reparse_point(item):
            with contextlib.suppress(OSError):
                item.rmdir()
    with contextlib.suppress(OSError):
        folder.rmdir()


def merge_project_keys(old_key: str, new_key: str, *, create: bool = False) -> list[str]:
    """Fold projects/<old_key>/ into projects/<new_key>/; return what happened.

    Only the two folders under projects/ change: no project's .remember link
    is touched, nothing is committed. Journal entries that clash are kept
    side by side the way every journal move keeps them; any other file the
    new key already has stays under the old key for a person to merge, since
    notes are written by hand. A move that fails is undone.
    """
    plan = plan_key_merge(old_key, new_key)
    if not plan.new_exists and not create:
        raise RuntimeError(f"projects/ 底下沒有 {new_key} 這個專案鍵(要新建就加 --create)")
    plan.new.mkdir(exist_ok=True)
    records: list[tuple[Path, Path, str]] = []
    lines: list[str] = []
    try:
        old_journal = plan.old / memory_paths.JOURNAL_DIR_NAME
        if old_journal.is_dir():
            target = plan.new / memory_paths.JOURNAL_DIR_NAME
            moved = _move_contents(old_journal, target, moves=records)
            lines.append(f"從舊鍵值 {old_key} 搬入 {moved} 項日誌")
            ignore = target / ".gitignore"
            if not ignore.exists():
                memory_paths._write_text_atomic(ignore, JOURNAL_GITIGNORE)
            for name in (".gitignore", MIGRATED_NOTE):
                (old_journal / name).unlink(missing_ok=True)
        for source, destination in plan.moves:
            memory_paths.assert_plain_path(source)
            memory_paths.assert_plain_path(destination)
            if destination.exists() or destination.is_symlink():
                plan.kept.append(source)
                continue
            records.append((source, destination, _journal_fingerprint(source)))
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(destination))
        if plan.moves:
            lines.append(f"從舊鍵值 {old_key} 搬入 {len(plan.moves)} 項筆記")
    except (OSError, RuntimeError) as exc:
        errors = _restore_journal_moves(records)
        if errors:
            raise JournalRecoveryError("專案鍵合併失敗;" + ";".join(errors)) from exc
        raise
    lines.extend(
        f"舊鍵值還留有 {source.relative_to(plan.old).as_posix()}"
        f"(新位置已有同名),請手動合併:{source}"
        for source in plan.kept
    )
    _prune_empty(plan.old)
    return lines


def rekey_journal(root: Path, old: Path, target: Path) -> list[str]:
    """Move a journal filed under the project's old key to its current one.

    Another machine may have moved it already and pulled the result, in
    which case the old journal is gone and only the link is repointed.
    """
    link = journal_link(root)
    _check_journal_tree(target)
    lines: list[str] = []
    if old.is_dir():
        # 日誌與專案層筆記(MEMORY.md、topics/)都由 merge_project_keys 搬;同名的留著讓人合併
        lines.extend(merge_project_keys(old.parent.name, target.parent.name, create=True))
    else:
        target.mkdir(parents=True, exist_ok=True)
    target_ignore = target / ".gitignore"
    if not target_ignore.exists():
        memory_paths._write_text_atomic(target_ignore, JOURNAL_GITIGNORE)
    _remove_journal_link(link, old)
    _create_journal_link(target, link)
    lines.append(f"連結 {link.name} -> {target}")
    try:
        lines.extend(point_project_entry(root, target))
    except (OSError, RuntimeError) as exc:
        lines.append(f"專案的 .remember 入口未建立:{exc}")
    return lines


def migrated_note(target: Path) -> str:
    return (
        f"Memory data migrated to:\n  {target}\n"
        "This directory is now empty; you may delete it.\n"
    )


def absorb_nested_journal(nested: Path, root: Path, *, old_journals: bool = True) -> list[str]:
    """Fold a subdirectory's own journal into its repository's.

    See memory_plan._nested_journal: the same two sources, in the same order.
    """
    target = project_journal_dir(memory_paths.project_key(root))
    link = journal_link(nested)
    local = link.is_dir() and not (link.is_symlink() or is_reparse_point(link))
    old = legacy_journal_dir(nested)
    migrate = old_journals and _is_legacy_journal(old)
    moves: list[tuple[Path, Path, str]] = []
    lines: list[str] = []
    emptied = linked = False
    try:
        if local:
            moved = _move_contents(link, target, include_metadata=True, moves=moves)
            os.rmdir(link)
            emptied = True
            _create_journal_link(target, link)
            linked = True
            lines.append(f"子目錄 {nested.name} 的日誌併入專案日誌({moved} 項),之後直接寫進去")
        if migrate:
            assert old is not None
            moved = _move_contents(old, target, moves=moves)
            memory_paths._write_text_atomic(old / MIGRATED_NOTE, migrated_note(target))
            lines.append(f"搬入子目錄 {nested.name} 的 {moved} 項舊日誌")
    except (OSError, RuntimeError) as exc:
        errors: list[str] = []
        try:
            if linked:
                _remove_journal_link(link, target)
            if emptied:
                link.mkdir(parents=True, exist_ok=True)
        except (OSError, RuntimeError) as restore_exc:
            errors.append(str(restore_exc))
        errors.extend(_restore_journal_moves(moves))
        if errors:
            raise JournalRecoveryError("子目錄日誌搬移失敗;" + ";".join(errors)) from exc
        raise
    return lines


def release_journal(root: Path) -> list[str]:
    """Undo adopt: the journal becomes a plain local directory again."""
    state, detail = journal_state(root)
    if state != "adopted":
        return []
    link = journal_link(root)
    target = Path(detail)
    _check_journal_tree(target)
    memory_paths.assert_plain_path(link.parent, directory=True)
    moves: list[tuple[Path, Path, str]] = []
    try:
        _remove_journal_link(link, target)
        moved = _move_contents(target, link, include_metadata=True, moves=moves)
    except (OSError, RuntimeError) as exc:
        errors = _restore_journal_moves(moves)
        try:
            if not (link.is_symlink() or is_reparse_point(link)):
                memory_paths.assert_plain_path(link, directory=True)
                if link.exists():
                    os.rmdir(link)
                _create_journal_link(target, link)
        except (OSError, RuntimeError) as restore_exc:
            errors.append(f"無法還原日誌連結 {link}:{restore_exc}")
        if errors:
            raise JournalRecoveryError("日誌移出失敗;" + ";".join(errors)) from exc
        raise
    lines = [f"日誌改回本機目錄 {link},搬回 {moved} 項"]
    try:
        lines.extend(point_project_entry(root, link))
    except (OSError, RuntimeError) as exc:
        lines.append(f"專案的 .remember 入口未更新:{exc}")
    return lines
