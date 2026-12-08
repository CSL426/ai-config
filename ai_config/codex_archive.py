"""Identify local Codex rollouts and archive them through the Codex CLI."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import messaging, pane_agents, paths
from .safety import is_reparse_point
from .subproc import UTF8

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_ROLLOUT = re.compile(rf"rollout-.*-({_UUID.pattern})\.jsonl", re.IGNORECASE)
_MAX_HEADER = 1024 * 1024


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


def _open_rollouts(proc: Path) -> set[Path]:
    files = set()
    try:
        descriptors = list((proc / "fd").iterdir())
    except OSError:
        return files
    for descriptor in descriptors:
        try:
            target = Path(os.readlink(descriptor))
        except OSError:
            continue
        if target.is_absolute() and _ROLLOUT.fullmatch(target.name):
            files.add(target)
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
    roots = {_canonical(Path(tempfile.gettempdir()))}
    if os.name != "nt":
        roots.add(_canonical(Path("/tmp")))  # noqa: S108 - matching existing cwd values only
    return roots


def _panes() -> Iterator[dict]:
    if not shutil.which("herdr"):
        return
    response = messaging._herdr("session", "list", "--json") or {}
    sessions = response.get("sessions")
    if not isinstance(sessions, list) or any(not isinstance(row, dict) for row in sessions):
        raise RuntimeError("無法列出本機 herdr session，無法確認哪些 Codex thread 正在使用")
    sockets = {session.get("socket_path") for session in sessions if session.get("running")}
    if any(not isinstance(socket, str) or not socket for socket in sockets):
        raise RuntimeError("執行中的 herdr session 缺少 socket 路徑")
    if explicit := os.environ.get("HERDR_SOCKET_PATH"):
        sockets.add(explicit)
    for socket_path in sorted(s for s in sockets if isinstance(s, str) and s):
        response = messaging._herdr("pane", "list", socket_path=socket_path) or {}
        result = response.get("result")
        panes = result.get("panes") if isinstance(result, dict) else None
        if not isinstance(panes, list) or any(not isinstance(row, dict) for row in panes):
            raise RuntimeError("無法讀取 herdr 窗格，無法確認哪些 Codex thread 正在使用")
        yield from panes


def _processes() -> Iterator[Path]:
    if pane_agents.PROC_ROOT.is_dir():
        for proc in pane_agents.PROC_ROOT.iterdir():
            if proc.name.isdigit() and pane_agents._matches_proc_kind(proc, pane_agents.CODEX)[0]:
                yield proc


def active() -> tuple[set[str], set[Path]]:
    """Protect threads open by a process or reported by any local herdr session."""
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
        for path in _open_rollouts(proc):
            if match := _ROLLOUT.fullmatch(path.name):
                threads.add(match[1].lower())
        threads.update(thread for arg in pane_agents._read_cmdline(proc) if (thread := _uuid(arg)))
        if pane_agents.process_environ(int(proc.name)).get("HERDR_PANE_ID"):
            try:
                cwd = _absolute(os.readlink(proc / "cwd").removesuffix(" (deleted)"))
            except OSError:
                continue
            if cwd is not None:
                directories.add(_canonical(cwd))
    return threads, directories


def _homes() -> dict[Path, set[str]]:
    # Distinct homes may use the same login but hold different rollouts.
    homes = {_canonical(home): set() for home in paths.HOME.glob(".codex*") if home.is_dir()}
    homes.setdefault(_home(os.environ), set()).add(os.environ.get("CODEX_SQLITE_HOME", ""))
    user = _canonical(paths.HOME)
    for proc in _processes():
        env = pane_agents.process_environ(int(proc.name))
        # Another HOME can belong to a separate login or an isolated test run.
        if _user_home(env) != user:
            continue
        override = env.get("CODEX_HOME")
        if not override or _absolute(override) is not None:
            homes.setdefault(_home(env), set()).add(env.get("CODEX_SQLITE_HOME", ""))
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


def _with_ancestors(threads: set[str], parents: Mapping[str, set[str]]) -> set[str]:
    protected = set(threads)
    pending = list(threads)
    while pending:
        thread = pending.pop()
        for parent in parents.get(thread, set()) - protected:
            protected.add(parent)
            pending.append(parent)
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
    return _with_ancestors(blocked, parents)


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
    env = dict(os.environ)
    env.pop("CODEX_SQLITE_HOME", None)
    env.pop("CODEX_EXEC_SERVER_URL", None)
    env.update(env_overrides)
    env["CODEX_HOME"] = str(rollout.home)
    if cutoff is not None and _recent(rollout.path, cutoff):
        raise RuntimeError("rollout 剛有活動，略過封存")
    result = subprocess.run(
        # An existing daemon may have been started with a different SQLite home.
        ["codex", "--no-daemon", "archive", rollout.thread], cwd=rollout.home, env=env,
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
            if thread in protected_threads(indexed, parents, disposable_only=True, cutoff=cutoff):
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
