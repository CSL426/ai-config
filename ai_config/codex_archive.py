"""Identify local Codex rollouts and archive them through the Codex CLI."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import messaging, pane_agents, paths
from .autoupdate import _herdr_binary
from .claude_plugin import codex_binary
from .safety import is_reparse_point
from .subproc import UTF8

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_ROLLOUT = re.compile(rf"rollout-.*-({_UUID.pattern})\.jsonl", re.IGNORECASE)
_MAX_HEADER = 1024 * 1024
_HOME_NAME = re.compile(r"\.codex(?:-[^\W_][\w-]*)?")


@dataclass(frozen=True)
class Rollout:
    home: Path
    path: Path
    thread: str
    cwd: Path
    parent: str = ""


def _uuid(value: object) -> str:
    return value.lower() if isinstance(value, str) and _UUID.fullmatch(value) else ""


def _absolute(value: object) -> Path | None:
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    candidate = Path(value)
    return candidate if candidate.is_absolute() else None


def _canonical(path: Path) -> Path:
    return path.resolve()


def _plain_rollout(root: Path, path: Path) -> bool:
    if not path.is_relative_to(root):
        return False
    for part in path.parents:
        if is_reparse_point(part):
            return False
        if part == root:
            break
    return stat.S_ISREG(path.lstat().st_mode) and not is_reparse_point(path)


def _read_rollout(home: Path, path: Path, *, archived: bool = False) -> Rollout | None:
    match = _ROLLOUT.fullmatch(path.name)
    root = home / ("archived_sessions" if archived else "sessions")
    try:
        if not match or not _plain_rollout(root, path):
            return None
        with path.open("rb") as stream:
            line = stream.readline(_MAX_HEADER + 1)
        row = json.loads(line) if len(line) <= _MAX_HEADER else None
        if not isinstance(row, dict) or row.get("type") != "session_meta":
            return None
        meta = row.get("payload")
        if not isinstance(meta, dict):
            return None
        thread = _uuid(meta.get("id"))
        cwd = _absolute(meta.get("cwd"))
        if thread == match[1].lower() and cwd is not None:
            source = meta.get("source")
            subagent = source.get("subagent") if isinstance(source, dict) else None
            spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
            parent = _uuid(spawn.get("parent_thread_id")) if isinstance(spawn, dict) else ""
            return Rollout(home, path, thread, cwd, parent)
    except (OSError, UnicodeError, ValueError):
        pass
    return None


def _files(home: Path) -> Iterator[Path]:
    root = home / "sessions"
    if is_reparse_point(root):
        return
    for directory, children, names in os.walk(root):
        where = Path(directory)
        children[:] = [name for name in children if not is_reparse_point(where / name)]
        for name in names:
            if _ROLLOUT.fullmatch(name):
                yield where / name


def _user_home(env: Mapping[str, str]) -> Path | None:
    home = _absolute(env.get("HOME") or env.get("USERPROFILE"))
    return _canonical(home) if home is not None else None


def _home(env: Mapping[str, str]) -> Path:
    override = env.get("CODEX_HOME")
    if override:
        home = _absolute(override)
        if home is None:
            raise RuntimeError("CODEX_HOME 必須是絕對路徑")
        return _canonical(home)
    return _canonical((_user_home(env) or paths.HOME) / ".codex")


def _finished(proc: Path) -> bool:
    # A zombie thread-group leader can still have workers holding rollout files.
    try:
        # Threads first, state last: a PID reused in between reads as alive.
        alone = all(task.name == proc.name for task in (proc / "task").iterdir())
        fields = (proc / "stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
        return alone and fields[0] in {"Z", "X", "x"}
    except (OSError, IndexError):
        pass
    # Reaped between two reads: the directory itself is gone.
    try:
        proc.lstat()
    except (FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return False
    return False


def _open_rollouts(proc: Path, *, strict: bool = False) -> set[Path]:
    files = set()
    try:
        descriptors = list((proc / "fd").iterdir())
    except (FileNotFoundError, ProcessLookupError):
        return files
    except OSError:
        # The process may have exited since the inventory was taken.
        if strict and not _finished(proc):
            raise
        return files
    for descriptor in descriptors:
        try:
            target = Path(os.readlink(descriptor))
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            if strict and not _finished(proc):
                raise
            continue
        if target.is_absolute() and _ROLLOUT.fullmatch(target.name.removesuffix(" (deleted)")):
            files.add(target.with_name(target.name.removesuffix(" (deleted)")))
    return files


def pane_rollout(pid: int, cwd_value: object, hint: str) -> tuple[Rollout, dict[str, str]] | None:
    """Corroborate the pane ID against the process and its original rollout cwd."""
    cwd = _absolute(cwd_value)
    env = pane_agents.process_environ(pid)
    if cwd is None or not env:
        return None
    home = _home(env)
    proc = pane_agents.PROC_ROOT / str(pid)
    opened = _open_rollouts(proc)
    matching = [
        row for path in sorted(opened)
        if (row := _read_rollout(home, path)) and _canonical(row.cwd) == _canonical(cwd)
    ]
    if not matching and not opened and _uuid(hint):
        # A Codex TUI attached to an app-server may not open its own rollout.
        # A herdr hint by itself cannot disambiguate two threads in one cwd.
        matching = [
            row for path in _files(home)
            if (row := _read_rollout(home, path)) and _canonical(row.cwd) == _canonical(cwd)
        ]
        if len(matching) != 1 or matching[0].thread != _uuid(hint):
            return None
    if len(matching) != 1:
        return None
    sqlite = env.get("CODEX_SQLITE_HOME")
    if sqlite and _absolute(sqlite) is None:
        return None
    return matching[0], {"CODEX_SQLITE_HOME": sqlite} if sqlite else {}


def _disposable(cwd: Path) -> bool:
    resolved = _canonical(cwd)
    if any(resolved.is_relative_to(root) for root in _temp_roots()):
        return True
    for index, component in enumerate(resolved.parts[:-1]):
        if component != ".worktree":
            continue
        worktree = Path(*resolved.parts[:index + 2])
        try:
            worktree.lstat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
    return False


def _temp_roots() -> set[Path]:
    root = (
        _absolute(os.environ.get("TEMP")) if paths.NATIVE_WINDOWS
        else Path("/tmp")  # noqa: S108 - only used to match working directories
    )
    if root is None:
        return set()
    root = _canonical(root)
    return set() if _canonical(paths.HOME).is_relative_to(root) else {root}


def _proc_entries() -> Iterator[Path]:
    for entry in pane_agents.PROC_ROOT.iterdir():
        if entry.name.isdigit():
            yield entry


def _proc_identity(proc: Path) -> tuple[str, list[str]]:
    try:
        comm = (proc / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except (FileNotFoundError, ProcessLookupError):
        comm = ""
    return comm, pane_agents._read_cmdline(proc)


def _herdr_running_without_launcher() -> bool:
    if any(os.environ.get(key) for key in ("HERDR_SOCKET_PATH", "HERDR_SESSION", "HERDR_PANE_ID")):
        return True
    config = (_absolute(os.environ.get("XDG_CONFIG_HOME")) or paths.HOME / ".config") / "herdr"
    if (config / "herdr.sock").exists() or any((config / "sessions").glob("*/herdr.sock")):
        return True
    if not pane_agents.PROC_ROOT.is_dir():
        return False
    for proc in _proc_entries():
        comm, args = _proc_identity(proc)
        if comm == "herdr" or (args and Path(args[0]).name == "herdr"):
            return True
    return False


def _panes() -> Iterator[dict]:
    if not shutil.which("herdr"):
        if _herdr_binary() or _herdr_running_without_launcher():
            raise RuntimeError("PATH 找不到 herdr，無法確認哪些 Codex thread 正在使用")
        return
    response = messaging._herdr("session", "list", "--json") or {}
    sessions = response.get("sessions")
    if not isinstance(sessions, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("running"), bool) for row in sessions
    ):
        raise RuntimeError("無法列出本機 herdr session，無法確認哪些 Codex thread 正在使用")
    sockets = set()
    for session in sessions:
        if session.get("connection_error"):
            raise RuntimeError("herdr session 無法連線，無法確認哪些 Codex thread 正在使用")
        socket_path = session.get("socket_path")
        if session["running"]:
            if not isinstance(socket_path, str) or not socket_path.strip():
                raise RuntimeError("執行中的 herdr session 缺少 socket 路徑")
            sockets.add(socket_path)
        elif isinstance(socket_path, str) and socket_path.strip():
            # The connection can be refused while a server socket is still present.
            if os.path.lexists(socket_path):
                raise RuntimeError("herdr socket 存在但無法連線，無法確認哪些 Codex thread 正在使用")
    if explicit := os.environ.get("HERDR_SOCKET_PATH"):
        sockets.add(explicit)
    for socket_path in sorted(sockets):
        response = messaging._herdr("pane", "list", socket_path=socket_path) or {}
        result = response.get("result")
        panes = result.get("panes") if isinstance(result, dict) else None
        if not isinstance(panes, list) or any(not isinstance(row, dict) for row in panes):
            raise RuntimeError("無法讀取 herdr 窗格，無法確認哪些 Codex thread 正在使用")
        yield from panes


def _processes() -> Iterator[Path]:
    if not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
        return
    for proc in _proc_entries():
        comm, args = _proc_identity(proc)
        argv0 = Path(args[0]).name if args else ""
        is_codex = (
            "codex" in {comm, argv0}
            or ({comm, argv0} & {"node", "nodejs"} and len(args) > 1
                and Path(args[1]).name in {"codex", "codex.js", "codex.mjs"})
        )
        # Pane discovery excludes app-server because it is not a TUI.
        # Its open files still protect conversations from archival.
        if is_codex and not _finished(proc):
            yield proc


def _require_process_inventory() -> None:
    if not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
        raise RuntimeError("無法讀取 /proc，無法確認哪些 Codex thread 正在使用")


def _process_activity(proc: Path) -> tuple[set[str], Path | None]:
    threads = {thread for arg in pane_agents._read_cmdline(proc) if (thread := _uuid(arg))}
    for path in _open_rollouts(proc, strict=True):
        if match := _ROLLOUT.fullmatch(path.name):
            threads.add(match[1].lower())
    try:
        cwd = _absolute(os.readlink(proc / "cwd").removesuffix(" (deleted)"))
    except (FileNotFoundError, ProcessLookupError):
        return threads, None
    except OSError:
        if not _finished(proc):
            raise
        return threads, None
    return threads, _canonical(cwd) if cwd is not None else None


def active() -> tuple[set[str], set[Path]]:
    """Protect threads open by a process or reported by any local herdr session."""
    _require_process_inventory()
    threads: set[str] = set()
    directories: set[Path] = set()
    for pane in _panes():
        if pane.get("agent") != "codex":
            continue
        if thread := _uuid(pane_agents.herdr_session_id(pane)):
            threads.add(thread)
        # Herdr can omit the ID or report one left over from a previous thread.
        cwds = {_canonical(cwd) for key in ("cwd", "foreground_cwd") if (cwd := _absolute(pane.get(key)))}
        if not cwds:
            raise RuntimeError("Codex 窗格缺少工作目錄，無法確認它正在使用的 thread")
        directories.update(cwds)
    for proc in _processes():
        proc_threads, cwd = _process_activity(proc)
        threads.update(proc_threads)
        if cwd is not None:
            directories.add(cwd)
    return threads, directories


def _homes() -> dict[Path, set[str]]:
    # Restrict discovery to account homes, including aliases between those homes.
    user = _canonical(paths.HOME)
    homes: dict[Path, set[str]] = {}
    for entry in user.glob(".codex*"):
        if not _HOME_NAME.fullmatch(entry.name) or not entry.is_dir():
            continue
        home = _canonical(entry)
        if home.parent == user and _HOME_NAME.fullmatch(home.name):
            homes.setdefault(home, set())

    def add_sqlite(env: Mapping[str, str]) -> None:
        override = env.get("CODEX_HOME")
        user_home = _user_home(env) or user
        named_home = _absolute(override) if override else user_home / ".codex"
        if named_home is None or named_home.parent != user or not _HOME_NAME.fullmatch(named_home.name):
            return
        home = _canonical(named_home)
        if home in homes:
            homes[home].add(env.get("CODEX_SQLITE_HOME", ""))

    add_sqlite(os.environ)
    for proc in _processes():
        env = pane_agents.process_environ(int(proc.name), proc_root=pane_agents.PROC_ROOT)
        if _user_home(env) == user:
            add_sqlite(env)
    return homes


def _rollouts(homes: set[Path]) -> tuple[dict[str, list[Rollout]], dict[str, set[str]]]:
    indexed: dict[str, list[Rollout]] = defaultdict(list)
    parents: dict[str, set[str]] = defaultdict(set)
    for home in sorted(homes):
        for path in sorted(_files(home)):
            if row := _read_rollout(home, path):
                indexed[row.thread].append(row)
                if row.parent:
                    parents[row.thread].add(row.parent)
        # An archived child can still link a live grandchild to its parent.
        folder = home / "archived_sessions"
        if folder.is_dir() and not is_reparse_point(folder):
            for path in folder.glob("rollout-*.jsonl"):
                row = _read_rollout(home, path, archived=True)
                if row and row.parent:
                    parents[row.thread].add(row.parent)
    return indexed, parents


def _related_threads(threads: set[str], links: Mapping[str, set[str]]) -> set[str]:
    protected = set(threads)
    pending = list(threads)
    while pending:
        thread = pending.pop()
        for related in links.get(thread, set()) - protected:
            protected.add(related)
            pending.append(related)
    return protected


def _recent(path: Path, cutoff: int) -> bool:
    try:
        return path.lstat().st_mtime_ns >= cutoff
    except FileNotFoundError:
        # A previous archive in this batch may have moved a spawned descendant.
        return False
    except OSError:
        return True


def protected_threads(
    indexed: Mapping[str, list[Rollout]], parents: Mapping[str, set[str]],
    *, disposable_only: bool = False, cutoff: int | None = None,
) -> set[str]:
    ids, directories = active()
    blocked = set(ids)
    for thread, rows in indexed.items():
        if any(
            _canonical(row.cwd) in directories
            or (disposable_only and not _disposable(row.cwd))
            or (cutoff is not None and _recent(row.path, cutoff))
            for row in rows
        ):
            blocked.add(thread)
    # Codex archives the spawned descendants of a thread as part of the same RPC.
    return _related_threads(blocked, parents)


def _still_protected(
    threads: set[str], indexed: Mapping[str, list[Rollout]], cutoff: int | None,
) -> bool:
    directories = set()
    for thread in threads:
        for row in indexed.get(thread, []):
            if not _disposable(row.cwd) or (cutoff is not None and _recent(row.path, cutoff)):
                return True
            directories.add(_canonical(row.cwd))
    # The batch already checked every herdr session. Recheck only evidence for
    # this thread and any descendants, including Codex processes started since.
    _require_process_inventory()
    for proc in _processes():
        active_ids, cwd = _process_activity(proc)
        if not threads.isdisjoint(active_ids) or cwd in directories:
            return True
    return False


def in_use(rollout: Rollout) -> bool:
    indexed, parents = _rollouts({rollout.home, *_homes()})
    return rollout.thread in protected_threads(indexed, parents)


def archive(rollout: Rollout, env_overrides: Mapping[str, str], *, cutoff: int | None = None) -> None:
    if _read_rollout(rollout.home, rollout.path) != rollout:
        raise RuntimeError("rollout 已經移動或變更")
    destination = rollout.home / "archived_sessions"
    if is_reparse_point(destination) or os.path.lexists(destination / rollout.path.name):
        raise RuntimeError("封存目錄是連結或已包含同名 rollout")
    siblings = [path for path in _files(rollout.home) if path.name.lower().endswith(f"-{rollout.thread}.jsonl")]
    if siblings != [rollout.path]:
        raise RuntimeError("同一個 Codex home 有多份同 ID 的 rollout")
    sqlite = env_overrides.get("CODEX_SQLITE_HOME")
    if sqlite and _absolute(sqlite) is None:
        raise RuntimeError("CODEX_SQLITE_HOME 必須是絕對路徑")
    binary = codex_binary()
    if binary is None:
        raise RuntimeError("找不到 Codex 執行檔")
    env = dict(os.environ)
    env.pop("CODEX_SQLITE_HOME", None)
    env.pop("CODEX_EXEC_SERVER_URL", None)
    env.update(env_overrides)
    env["CODEX_HOME"] = str(rollout.home)
    if cutoff is not None and _recent(rollout.path, cutoff):
        raise RuntimeError("rollout 剛有活動，略過封存")
    result = subprocess.run(
        # An existing daemon may have been started with a different SQLite home.
        [os.path.abspath(binary), "--no-daemon", "archive", rollout.thread], cwd=rollout.home, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, **UTF8,
        timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f"codex 結束碼 {result.returncode}")
    saved = _read_rollout(rollout.home, destination / rollout.path.name, archived=True)
    if rollout.path.exists() or not saved or saved.thread != rollout.thread or saved.cwd != rollout.cwd:
        raise RuntimeError("Codex 回報成功，但無法驗證 rollout 已封存")


def tidy(*, dry_run: bool, older_than_hours: int | None = None, json_output: bool = False) -> int:
    log = sys.stderr if json_output else sys.stdout
    cutoff = None if older_than_hours is None else time.time_ns() - older_than_hours * 3600 * 10**9
    homes = _homes()
    indexed, parents = _rollouts(set(homes))
    protected = protected_threads(indexed, parents, disposable_only=True, cutoff=cutoff)
    children: dict[str, set[str]] = defaultdict(set)
    for child, ancestors in parents.items():
        for parent in ancestors:
            children[parent].add(child)
    count = archived = failed = 0
    for thread, rows in indexed.items():
        if thread in protected:
            continue
        # Keep the same preview and execution order when copies exist in several homes.
        row = rows[0]
        count += 1
        if dry_run:
            print(f"預計封存 {thread}  {str(row.cwd)!r}  [{row.home.name}]", file=log)
            continue
        try:
            sqlite = homes[row.home] - {""}
            if len(sqlite) > 1:
                raise RuntimeError("無法判定這個 Codex home 使用的 SQLite 目錄")
            overrides = {"CODEX_SQLITE_HOME": sqlite.pop()} if sqlite else {}
            related = _related_threads({thread}, children)
            if _still_protected(related, indexed, cutoff):
                print(f"略過 {thread}，Codex thread 正在使用、近期有活動或工作目錄已變更", file=log)
                continue
            if row.path.exists() or _read_rollout(
                row.home, row.home / "archived_sessions" / row.path.name, archived=True,
            ) is None:
                archive(row, overrides, cutoff=cutoff)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"封存失敗 {thread}：{exc}", file=log)
            failed += 1
            continue
        archived += 1
        print(f"已封存 {thread}  {str(row.cwd)!r}  [{row.home.name}]", file=log)
    if json_output:
        print(json.dumps({"archived": archived, "failed": failed}))
    elif dry_run and count:
        print(f"共 {count} 個 Codex thread，加 --yes 才會封存")
    elif not count:
        print("沒有符合條件的 Codex thread")
    return int(failed > 0)
