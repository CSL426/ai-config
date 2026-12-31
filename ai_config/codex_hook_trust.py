"""Approve only local hooks that acg deployed or Herdr installed."""

import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .claude_plugin import codex_binary
from .console import log_warn
from .memory_paths import assert_plain_path
from .review import strip_extended_prefix
from .safety import is_reparse_point
from .subproc import UTF8

_TIMEOUT = 25
_INITIALIZE_TIMEOUT = 120
_SNAPSHOT_TIMEOUT = 5.0
_SERVER_ERRORS = (OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError)
_HASH = re.compile(r"sha256:[0-9a-f]{64}")
_HERDR_ACTIONS = {
    "SessionStart": {"session", "idle"},
    "PermissionRequest": {"blocked"},
    "PreToolUse": {"working"},
    "UserPromptSubmit": {"working"},
    "Stop": {"idle"},
    "Interrupt": {"idle"},
}


# 只是提醒用的查詢:問不到就算了,不能拖垮 acg update
_ASK_LIMIT = 20.0


class _AppServer:
    """One bounded stdio connection, independent of the user's running daemon."""

    def __init__(self, child: subprocess.Popen[str]) -> None:
        self.child = child
        self.pending: queue.Queue = queue.Queue()
        self.ident = 0
        self.deadline = time.monotonic() + _INITIALIZE_TIMEOUT
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            assert self.child.stdout is not None
            for line in self.child.stdout:
                self.pending.put(line)
        finally:
            self.pending.put(None)

    def send(self, message: dict) -> None:
        assert self.child.stdin is not None
        self.child.stdin.write(json.dumps(message) + "\n")
        self.child.stdin.flush()

    def call(self, method: str, params: dict) -> dict:
        self.ident += 1
        self.send({"id": self.ident, "method": method, "params": params})
        while True:
            try:
                line = self.pending.get(timeout=max(0, self.deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError(f"Codex {method} 沒有回應") from None
            if line is None or time.monotonic() > self.deadline:
                raise RuntimeError(f"Codex {method} 沒有完成")
            message = json.loads(line)
            if not isinstance(message, dict) or message.get("id") != self.ident:
                continue
            if "error" in message or not isinstance(message.get("result"), dict):
                raise RuntimeError(f"Codex 不支援或拒絕 {method}")
            return message["result"]

    def close(self) -> None:
        # Closing stdin lets npm's wrapper and its child exit on Windows too.
        assert self.child.stdin is not None and self.child.stdout is not None
        with suppress(OSError):
            self.child.stdin.close()
        try:
            self.child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait(timeout=2)
        finally:
            self.child.stdout.close()


@dataclass(frozen=True)
class Candidate:
    event: str
    group: int
    index: int
    matcher: str | None
    entry: dict
    script: Path | None = None
    script_bytes: bytes | None = None

    def key_tail(self) -> str:
        event = re.sub(r"(?<!^)(?=[A-Z])", "_", self.event).lower()
        return f":{event}:{self.group}:{self.index}"

    def matches(self, row: dict, hooks_path: Path) -> bool:
        source = row.get("sourcePath")
        return (
            isinstance(source, str) and _same_path(Path(source), hooks_path)
            and row.get("key") == source + self.key_tail()
            and row.get("source") == "user" and row.get("isManaged") is False
            and row.get("handlerType") == "command" and row.get("enabled") is True
            and row.get("eventName") == self.event[0].lower() + self.event[1:]
            and row.get("matcher") == self.matcher
            and row.get("command") == self.entry.get("command")
            and row.get("timeoutSec") == self.entry.get("timeout")
            and row.get("statusMessage") == self.entry.get("statusMessage")
            and row.get("async") == self.entry.get("async", False)
        )


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(strip_extended_prefix(str(left)))) == (
        os.path.normcase(os.path.abspath(strip_extended_prefix(str(right))))
    )


def _herdr_script(home: Path, event: str, matcher: str | None, entry: dict) -> Path | None:
    if matcher or set(entry) != {"type", "command", "timeout"} or entry["timeout"] != 10:
        return None
    bash = home / "herdr-agent-state.sh"
    bash_literal = "'" + str(bash).replace("'", "'\"'\"'") + "'"
    powershell = home / "herdr-agent-state.ps1"
    for action in _HERDR_ACTIONS.get(event, ()):
        if entry["command"] == f"bash {bash_literal} {action}":
            return bash
        if not any(char in str(powershell) for char in '%!"\r\n') and entry["command"] == (
            f'powershell -NoProfile -ExecutionPolicy Bypass -File "{powershell}" {action}'
        ):
            return powershell
    return None


def _expected_script_bytes(herdr_scripts: Mapping[Path, bytes], script: Path) -> bytes | None:
    for expected_path, expected_bytes in herdr_scripts.items():
        if _same_path(expected_path, script):
            return expected_bytes
    return None


def candidates(
    home: Path,
    document: dict,
    projected: dict,
    *,
    herdr_scripts: Mapping[Path, bytes] | None = None,
) -> list[Candidate]:
    """Match exact generated handlers, or freshly installed Herdr integration scripts."""
    found = []
    events = document.get("hooks")
    if not isinstance(events, dict):
        return found
    for event, groups in events.items():
        for group, row in enumerate(groups if isinstance(groups, list) else []):
            entries = row.get("hooks") if isinstance(row, dict) else None
            for index, entry in enumerate(entries if isinstance(entries, list) else []):
                if not isinstance(entry, dict) or entry.get("type") != "command":
                    continue
                matcher = row.get("matcher") or None
                label = entry.get("statusMessage")
                expected = projected.get((event, label)) if isinstance(label, str) else None
                if expected == (matcher, entry):
                    found.append(Candidate(event, group, index, matcher, entry))
                    continue
                if not herdr_scripts:
                    continue
                script = _herdr_script(home, event, matcher, entry)
                if script is None:
                    continue
                expected_bytes = _expected_script_bytes(herdr_scripts, script)
                if expected_bytes is None:
                    continue
                try:
                    assert_plain_path(script, directory=False)
                    content = script.read_bytes()
                except (OSError, RuntimeError):
                    log_warn(f"Codex ({home.name}) 無法驗證 Herdr integration hook 的腳本")
                    continue
                if content != expected_bytes:
                    log_warn(f"Codex ({home.name}) Herdr integration hook 的腳本內容與剛安裝的版本不符")
                    continue
                header = content[:4096].splitlines()[:12]
                if b"# installed by herdr" in header and b"# HERDR_INTEGRATION_ID=codex" in header:
                    found.append(Candidate(event, group, index, matcher, entry, script, content))
                else:
                    log_warn(f"Codex ({home.name}) Herdr integration hook 的腳本檔頭不符")
    return found


def _config_target(home: Path, allowed_configs: list[Path]) -> Path:
    config = home / "config.toml"
    assert_plain_path(config.parent, directory=True)
    if not is_reparse_point(config):
        assert_plain_path(config, directory=False)
        return config
    # Multi-account installations can share the default config. Only allow a
    # direct link to another known home's regular file.
    if not config.is_symlink():
        raise RuntimeError("Codex config.toml 不是一般檔案或已知帳號的連結")
    link = Path(strip_extended_prefix(str(config.readlink())))
    target = Path(os.path.abspath(config.parent / link))
    if not any(_same_path(target, candidate) for candidate in allowed_configs):
        raise RuntimeError("Codex config.toml 連結不在這批帳號內")
    assert_plain_path(target, directory=False)
    if not target.is_file():
        raise RuntimeError("Codex config.toml 連結目標不存在")
    return target


def _version(rpc: _AppServer, cwd: Path, target: Path, config_path: Path) -> str | None:
    result = rpc.call("config/read", {"cwd": str(cwd), "includeLayers": True})
    layers = result.get("layers")
    if not isinstance(layers, list):
        raise TypeError("Codex 設定層清單格式不符")
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        name = layer.get("name", {})
        if not isinstance(name, dict) or name.get("type") != "user" or name.get("profile") is not None:
            continue
        file = name.get("file")
        if isinstance(file, str) and any(
            _same_path(Path(file), path) for path in (target, config_path)
        ) and isinstance(layer.get("version"), str):
            return layer["version"]
    if target.exists():
        raise RuntimeError("Codex 回報的設定檔路徑不符")
    return None


def _inventory(rpc: _AppServer, cwd: Path) -> list[dict]:
    raw = rpc.call("hooks/list", {"cwds": [str(cwd)]}).get("data")
    if (not isinstance(raw, list) or len(raw) != 1 or not isinstance(raw[0], dict)
            or raw[0].get("errors")):
        raise RuntimeError("Codex 無法列出 hook 清單")
    rows = raw[0].get("hooks")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("Codex hook 清單格式不符")
    return rows


def _approve(rpc: _AppServer, cwd: Path, hooks_path: Path, hooks_bytes: bytes,
             allowed_configs: list[Path], selected: list[Candidate]) -> None:
    home = hooks_path.parent
    target = _config_target(home, allowed_configs)
    version = _version(rpc, cwd, target, home / "config.toml")
    rows = _inventory(rpc, cwd)
    updates = {}
    for candidate in selected:
        matches = [row for row in rows if candidate.matches(row, hooks_path)]
        if len(matches) != 1:
            log_warn(f"Codex ({home.name}) hook 來源或內容不符:{candidate.key_tail()}。可用 /hooks 檢查。")
            continue
        row = matches[0]
        trust_status = row.get("trustStatus")
        if trust_status == "trusted":
            continue
        if candidate.script is not None and trust_status == "modified":
            log_warn(
                f"Codex ({home.name}) 第三方腳本 hook 狀態為 modified，不自動信任:"
                f"{candidate.key_tail()}。可用 /hooks 檢查。"
            )
            continue
        allowed_statuses = ("untrusted",) if candidate.script is not None else ("untrusted", "modified")
        current_hash = row.get("currentHash")
        if (not isinstance(current_hash, str) or not _HASH.fullmatch(current_hash)
                or trust_status not in allowed_statuses):
            log_warn(f"Codex ({home.name}) hook 信任狀態或雜湊不符:{candidate.key_tail()}")
            continue
        updates[row["key"]] = {"trusted_hash": current_hash}

    if not updates:
        return
    assert_plain_path(hooks_path, directory=False)
    if hooks_path.read_bytes() != hooks_bytes or target != _config_target(home, allowed_configs):
        raise RuntimeError("Codex hook 或設定檔路徑在檢查後已變動")
    for candidate in selected:
        if candidate.script is not None:
            assert_plain_path(candidate.script, directory=False)
            if candidate.script.read_bytes() != candidate.script_bytes:
                raise RuntimeError("Herdr integration 腳本在檢查後已變動")

    # Same field-scoped writer used by Codex's /hooks UI. Its expected version
    # guards concurrent config edits and the upsert keeps unrelated state.
    rpc.call("config/batchWrite", {
        "edits": [{"keyPath": "hooks.state", "value": updates, "mergeStrategy": "upsert"}],
        "filePath": str(target),
        "expectedVersion": version,
        "reloadUserConfig": True,
    })
    current = _inventory(rpc, cwd)
    if any(not any(row.get("key") == key and row.get("trustStatus") == "trusted"
                   and row.get("currentHash") == state["trusted_hash"] for row in current)
           for key, state in updates.items()):
        raise RuntimeError("Codex 未確認 hook 信任已生效")


def _snapshot_state(src: Path, dest: Path) -> None:
    assert_plain_path(src, directory=False)
    deadline = time.monotonic() + _SNAPSHOT_TIMEOUT

    def check_deadline(status: int, remaining: int, total: int) -> None:
        # sqlite3.backup retries SQLITE_BUSY even after the connection timeout.
        if time.monotonic() >= deadline:
            raise TimeoutError("Codex state backup timed out")

    uri = Path(strip_extended_prefix(str(src.absolute()))).as_uri() + "?mode=ro"
    with (
        closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as source,
        closing(sqlite3.connect(dest)) as target,
    ):
        source.backup(target, pages=256, progress=check_deadline, sleep=0.05)


def _snapshot_states(home: Path, cwd: Path) -> None:
    # An empty SQLite home makes app-server rebuild the entire session index.
    # Each index is optional: a failed backup must never block hook approval.
    try:
        sources = list(home.iterdir())
    except OSError:
        return
    for src in sources:
        if not re.fullmatch(r"state_[0-9]+\.sqlite", src.name):
            continue
        dest = cwd / src.name
        try:
            _snapshot_state(src, dest)
        except (sqlite3.Error, OSError, RuntimeError):
            for suffix in ("", "-wal", "-shm", "-journal"):
                with suppress(OSError):
                    dest.with_name(dest.name + suffix).unlink(missing_ok=True)


def _stderr_tail(path: Path) -> str:
    # A noisy server must neither fill a pipe nor make us read the entire log.
    with suppress(OSError), path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - 4096))
        lines = handle.read().decode("utf-8", errors="replace").splitlines()
        return "\n".join([line for line in lines if line.strip()][-5:])[-500:]
    return ""


@contextmanager
def _scratch(account: str) -> Iterator[Path]:
    directory = tempfile.mkdtemp(prefix="acg-codex-hooks-")
    try:
        yield Path(directory).resolve()
    finally:
        # A locked log must not turn a finished approval into a failure, but
        # whatever stays behind can include the session index, so name it.
        shutil.rmtree(directory, ignore_errors=True)
        if os.path.exists(directory):
            log_warn(f"Codex ({account}) 暫存目錄刪不掉,請手動刪除:{directory}")


@contextmanager
def _server(home: Path, limit: "float | None" = None) -> "Iterator[tuple[_AppServer, Path]]":
    """A private app-server for this account, initialized; its stderr joins any error as a note.

    `limit` caps the whole exchange for callers that would rather go without an answer.
    """
    binary = codex_binary()
    if not binary:
        raise RuntimeError("找不到 codex")
    with _scratch(home.name) as cwd:
        _snapshot_states(home, cwd)
        log = cwd / "app-server.stderr"
        try:
            with log.open("wb") as stderr:
                child = subprocess.Popen(
                    [binary, "app-server", "--stdio"], cwd=cwd,
                    env={**os.environ, "CODEX_HOME": str(home), "CODEX_SQLITE_HOME": str(cwd)},
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                    text=True, **UTF8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            rpc = _AppServer(child)
            try:
                if limit is not None:
                    rpc.deadline = time.monotonic() + limit
                rpc.call("initialize", {"clientInfo": {"name": "acg", "version": "1"}})
                if limit is None:
                    rpc.deadline = time.monotonic() + _TIMEOUT
                rpc.send({"method": "initialized"})
                yield rpc, cwd
            finally:
                rpc.close()
        except _SERVER_ERRORS as exc:
            if tail := _stderr_tail(log):
                exc.add_note(tail)
            raise


def approve(hooks_path: Path, hooks_bytes: bytes, selected: list[Candidate],
            homes: list[Path]) -> None:
    if not selected:
        return
    home = hooks_path.parent.absolute()
    allowed_configs = [path.absolute() / "config.toml" for path in homes]
    try:
        _config_target(home, allowed_configs)
        with _server(home) as (rpc, cwd):
            _approve(rpc, cwd, home / hooks_path.name, hooks_bytes, allowed_configs, selected)
    except _SERVER_ERRORS as exc:
        detail = "".join(f"\n{note}" for note in getattr(exc, "__notes__", ()))
        log_warn(f"Codex ({home.name}) 無法自動信任 hook:{exc}。可用 /hooks 檢查。{detail}")


def unapproved(home: Path) -> "list[str] | None":
    """The enabled hooks Codex will not run until someone approves them; None when it cannot say.

    A plugin's hooks are one item under the plugin's name: its update is what
    asks for the review, and its command lines do not say whose they are.
    """
    try:
        with _server(home.absolute(), _ASK_LIMIT) as (rpc, cwd):
            rows = _inventory(rpc, cwd)
    except _SERVER_ERRORS:
        return None
    found: list[str] = []
    plugins: dict[str, list[str]] = {}
    for row in rows:
        if row.get("enabled") is False or row.get("trustStatus") not in ("untrusted", "modified"):
            continue
        event = str(row.get("eventName") or "?")
        if row.get("pluginId"):
            plugins.setdefault(str(row["pluginId"]), []).append(event)
        else:
            found.append(f"{event}:{str(row.get('command') or row.get('key') or '')[:80]}")
    return [f"外掛 {name}（{'、'.join(events)}）" for name, events in plugins.items()] + found


def review_state() -> list[dict]:
    """What each Codex account still waits on: `waiting` is None when Codex cannot say."""
    from .shared_hooks import codex_homes

    return [{"home": home.name, "waiting": unapproved(home)}
            for home in codex_homes() if (home / "config.toml").is_file()]
