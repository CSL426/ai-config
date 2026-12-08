"""Passing messages between live agent sessions.

Claude sessions can already reach each other; Codex and Antigravity
sessions could not be reached at all. acg acts as the post office: it
lists who is on line across tools and delivers a message by name.

Codex: a TUI attached to the account's app-server daemon (started with
`--remote unix://`) can be listed and queued into (`thread/queue/add`, the
call `codex queue` makes). acg no longer starts TUIs that way: messages go
through herdr or a one-off `-p`/`exec` run, so this path only reaches a TUI
someone attached by hand. It is Codex's own internal protocol, so failures
are reported plainly rather than papered over.

Windows: the daemon's socket is a real AF_UNIX socket there too, but
CPython on Windows has no AF_UNIX, so acg talks through
`codex app-server proxy`, which relays its stdin and stdout to the
socket. acg's own Claude channel listens on a named pipe instead.

herdr: an agent started in a herdr pane, of any tool, is reached by
herdr typing the message into its terminal (`pane send-text`, 1.2 s pause,
`pane send-keys Enter`) after confirming the input box holds no draft.
Claude sessions inside herdr prefer herdr over the Claude channel; the
channel is used only outside herdr.
"""

import base64
import io
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Self, cast

from .paths import HOME
from .processes import pid_alive
from .subproc import NATIVE, UTF8

SOCKET = Path("app-server-control") / "app-server-control.sock"


class MessagingError(Exception):
    """A message could not be listed, delivered or answered."""


@dataclass
class Peer:
    tool: str
    id: str
    name: str
    account: str
    cwd: str
    status: str
    home: "Path | None" = None
    pid: int = 0
    # 收不到時說明原因;空字串代表送得進去
    unreachable: str = ""
    # "herdr":由 herdr 打字進它的終端機;空字串是工具自己的管道
    via: str = ""
    # 也在 herdr 窗格裡跑時的窗格編號與 herdr 名稱:合併成一行後還要找得到它
    pane: str = ""
    pane_name: str = ""
    # herdr 存下的 SSH 機器標籤;空字串是這台。窗格編號每台都從 w1:p1 起算,遠端一定要帶它
    machine: str = ""

    @property
    def label(self) -> str:
        base = self.name or self.id
        return f"{base}@{self.machine}" if self.machine else base


class _ProxyStream:
    """The daemon's socket through `codex app-server proxy`, for a Python without AF_UNIX."""

    def __init__(self, path: Path, timeout: float) -> None:
        self._timeout = timeout
        self._proc = subprocess.Popen(
            _proxy_argv(path), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._chunks: queue.Queue = queue.Queue()
        self._ended = False
        # pipe 在 Windows 上不能 select;讀取交給一條執行緒,逾時才有辦法做
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self._proc.stdout is not None
        while True:
            try:
                # Popen(bufsize=-1) 的 stdout 是 BufferedReader,型別存根只寫 IO[bytes]
                chunk = cast(io.BufferedReader, self._proc.stdout).read1(65536)
            except (OSError, ValueError):
                chunk = b""
            self._chunks.put(chunk)
            if not chunk:
                return

    def sendall(self, data: bytes) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(data)
        self._proc.stdin.flush()

    def recv(self, _size: int) -> bytes:
        if self._ended:
            return b""
        try:
            chunk = self._chunks.get(timeout=self._timeout)
        except queue.Empty:
            raise TimeoutError("codex app-server proxy 沒有回應") from None
        self._ended = not chunk
        return chunk

    def close(self) -> None:
        # 先關 pipe:proxy 讀到 EOF 就自己結束。npm 版是 cmd → node → codex.exe,
        # kill 只殺得到最外層的 cmd,裡面兩層要靠 pipe 斷掉才會退
        for stream in (self._proc.stdin, self._proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()


def _proxy_argv(path: Path) -> list:
    return [_codex_binary(), "app-server", "proxy", "--sock", str(path)]


_VIA_PROXY = not hasattr(socket, "AF_UNIX")


def _connect(path: Path, timeout: float):
    if _VIA_PROXY:
        return _ProxyStream(path, timeout)
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(timeout)
        sock.connect(str(path))
    except OSError:
        sock.close()
        raise
    return sock


class _WebSocket:
    """Just enough of RFC 6455 for one JSON-RPC client over the daemon's socket."""

    def __init__(self, path: Path, timeout: float = 10.0) -> None:
        self._sock = _connect(path, timeout)
        try:
            self._handshake()
        except BaseException:
            # proxy 是子行程,握手失敗不收掉就會留在背景
            self._sock.close()
            raise

    def _handshake(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        self._sock.sendall((
            "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise MessagingError("Codex daemon 沒有完成連線")
            head += chunk
        status, _, rest = head.partition(b"\r\n\r\n")
        if b" 101 " not in status.split(b"\r\n", 1)[0]:
            raise MessagingError("Codex daemon 拒絕了連線")
        self._buffer = rest

    def close(self) -> None:
        self._sock.close()

    def send(self, message: dict) -> None:
        data = json.dumps(message).encode()
        mask = os.urandom(4)
        size = len(data)
        if size < 126:
            head = bytes([0x81, 0x80 | size])
        elif size < 65536:
            head = bytes([0x81, 0x80 | 126]) + struct.pack(">H", size)
        else:
            head = bytes([0x81, 0x80 | 127]) + struct.pack(">Q", size)
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
        self._sock.sendall(head + mask + masked)

    def _read(self, size: int) -> bytes:
        while len(self._buffer) < size:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise MessagingError("Codex daemon 中斷了連線")
            self._buffer += chunk
        out, self._buffer = self._buffer[:size], self._buffer[size:]
        return out

    def receive(self) -> dict:
        while True:
            first, second = self._read(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack(">H", self._read(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(size)
            opcode = first & 0x0F
            if opcode == 8:
                raise MessagingError("Codex daemon 關閉了連線")
            if opcode in (1, 2):
                return json.loads(payload)


class CodexDaemon:
    """One account's app-server daemon, reached over its control socket."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self._ws = _WebSocket(socket_path(home))
        self._next = 0
        try:
            # thread/queue/add 是 experimental 方法,要先宣告才能用
            self.call("initialize", {
                "clientInfo": {"name": "acg", "version": "1"},
                "capabilities": {"experimentalApi": True},
            })
            self._ws.send({"jsonrpc": "2.0", "method": "initialized"})
        except BaseException:
            self._ws.close()
            raise

    def __enter__(self) -> "Self":
        return self

    def __exit__(self, *_exc) -> None:
        self._ws.close()

    def call(self, method: str, params: dict) -> dict:
        self._next += 1
        ident = self._next
        self._ws.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        while True:
            message = self._ws.receive()
            if message.get("id") != ident:
                continue  # 通知與別人的回應,這裡用不到
            if "error" in message:
                raise MessagingError(f"{method}:{message['error'].get('message', message['error'])}")
            return message.get("result") or {}


def socket_path(home: Path) -> Path:
    return home / SOCKET


def codex_homes_with_daemon() -> list:
    """Every ~/.codex* home whose daemon socket is there.

    One daemon per CODEX_HOME, not per account: two homes sharing a
    login still run separate daemons, and a TUI attaches to the one of
    the home it was started in.
    """
    # Windows 的 AF_UNIX socket 是 reparse point;不跟著它走,只看它在不在
    return [
        home
        for home in sorted(HOME.glob(".codex*"))
        if home.is_dir() and os.path.lexists(socket_path(home))
    ]


def _account(home: Path) -> str:
    return home.name.removeprefix(".codex").lstrip("-") or "default"


def codex_peers() -> list:
    """Threads the daemons have loaded, minus the sub-agents they spawned."""
    peers = []
    for home in codex_homes_with_daemon():
        try:
            with CodexDaemon(home) as daemon:
                ids = daemon.call("thread/loaded/list", {}).get("data", [])
                for thread_id in ids:
                    thread = daemon.call("thread/read", {"threadId": thread_id}).get("thread", {})
                    # 子 agent 的 source 是物件;ephemeral 是 codex 產生標題這類一次性的 thread。
                    # 兩種都是工具,不是能講話的對象
                    if isinstance(thread.get("source"), dict) or thread.get("ephemeral"):
                        continue
                    peers.append(Peer(
                        tool="codex", id=thread_id, name=thread.get("name") or "",
                        account=_account(home), cwd=thread.get("cwd") or "",
                        status=(thread.get("status") or {}).get("type", ""), home=home,
                    ))
        except (OSError, MessagingError):
            continue  # socket 留著但 daemon 已經不在;列表不因一個帳號壞掉就失敗
    return peers


def channel_dir() -> Path:
    """Where acg's Claude channel servers leave their delivery sockets."""
    base = os.environ.get("XDG_STATE_HOME") or str(HOME / ".local" / "state")
    return Path(base) / "acg" / "msg" / "claude"


# Windows 上 channel 聽的是 named pipe;這個檔只記 pipe 名稱,有它才算收得到
_CHANNEL_SUFFIX = ".pipe" if os.name == "nt" else ".sock"


def channel_socket(claude_pid: int) -> Path:
    """Where a Claude session's channel can be reached: the socket, or on Windows the pipe's name."""
    return channel_dir() / f"{claude_pid}{_CHANNEL_SUFFIX}"


def claude_peers() -> list:
    """Running Claude Code sessions, from the records Claude keeps per process.

    sessions/<pid>.json is Claude Code's internal state, not an interface;
    anything unreadable is skipped rather than guessed at.
    """
    from .paths import CLAUDE_HOME

    # 被 signal 直接殺掉的 channel 來不及收尾;行程已經不在的 socket 順手清掉
    for stale in channel_dir().glob(f"*{_CHANNEL_SUFFIX}") if channel_dir().is_dir() else ():
        try:
            if not pid_alive(int(stale.stem)):
                stale.unlink()
        except (ValueError, OSError):
            continue
    peers = []
    for path in sorted((CLAUDE_HOME / "sessions").glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            pid = int(record["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if record.get("kind") not in (None, "interactive") or not pid_alive(pid):
            continue
        reachable = channel_socket(pid).exists()
        peers.append(Peer(
            tool="claude", id=str(record.get("sessionId") or pid),
            name=str(record.get("name") or ""), account="", cwd=str(record.get("cwd") or ""),
            status=str(record.get("status") or ""), home=None, pid=pid,
            # 送信不需要 channel,只有收信要;說清楚免得對方以為自己的送信壞了
            unreachable="" if reachable else "這個 session 不是用 claude-msg 開的,只能發訊息、收不到",
        ))
    return peers


_TITLE = re.compile(r'^title:\s*"(.*)"\s*$', re.MULTILINE)


def agy_peers() -> list:
    """Antigravity conversations open in a TUI right now.

    An open conversation holds a flock on presence/<id>.lock; the files
    themselves stay behind long after, so only the held lock counts.
    Nothing can be delivered into an open TUI: it keeps its own state and
    a message sent past it forks the conversation.
    """
    root = HOME / ".gemini" / "antigravity-cli"
    peers = []
    for lock in sorted((root / "presence").glob("*.lock")):
        if not _lock_held(lock):
            continue
        conversation = lock.stem
        title = ""
        try:
            found = _TITLE.search((root / "annotations" / f"{conversation}.pbtxt").read_text(encoding="utf-8"))
            title = found.group(1) if found else ""
        except OSError:
            pass
        peers.append(Peer(
            tool="agy", id=conversation, name=title, account="", cwd="", status="open",
            pid=_lock_holder(lock),
            unreachable=(
                "Antigravity 開著的對話收不到外部訊息;它能用 acg msg send 主動傳話,"
                "在 herdr 裡開的 Antigravity 則收得到"
            ),
        ))
    return peers


def _lock_holder(path: Path) -> int:
    """The pid holding a flock on this file, from /proc/locks; 0 where that cannot be told."""
    try:
        found = path.stat()
        listed = Path("/proc/locks").read_text(encoding="utf-8")
    except OSError:
        return 0
    # 1: FLOCK  ADVISORY  WRITE 2840782 08:02:102367394 0 EOF(裝置號是十六進位)
    where = f"{os.major(found.st_dev):02x}:{os.minor(found.st_dev):02x}:{found.st_ino}"
    for line in listed.splitlines():
        fields = line.split()
        if len(fields) > 5 and fields[1] == "FLOCK" and fields[5] == where and fields[4].isdigit():
            return int(fields[4])
    return 0


def _herdr_socket() -> str:
    """The socket of the herdr session herdr's own CLI talks to.

    HERDR_SOCKET_PATH wins over HERDR_SESSION, which wins over the default
    session (checked against herdr 0.9.3). Empty when it cannot be told.
    """
    explicit = os.environ.get("HERDR_SOCKET_PATH", "").strip()
    if explicit:
        return explicit
    wanted = os.environ.get("HERDR_SESSION", "").strip()
    listed = _herdr("session", "list", "--json", timeout=5.0)
    sessions = (listed or {}).get("sessions")
    for session in sessions if isinstance(sessions, list) else []:
        if not isinstance(session, dict):
            continue
        if (session.get("name") == wanted) if wanted else session.get("default"):
            return str(session.get("socket_path") or "")
    return ""


def _herdr_pane(pid: int, socket_path: str) -> str:
    """The pane of that herdr session a process runs in; empty where that cannot be told.

    Pane ids repeat across herdr sessions: every session has a w1:p1.
    """
    if not pid or not socket_path:
        return ""
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return ""
    values = dict(
        entry.decode("utf-8", "replace").split("=", 1)
        for entry in environ.split(b"\0") if b"=" in entry
    )
    if os.path.normpath(values.get("HERDR_SOCKET_PATH", "")) != os.path.normpath(socket_path):
        return ""
    return values.get("HERDR_PANE_ID", "")


def _started(pid: int) -> float:
    """When a process started, in epoch seconds; 0 where that cannot be told."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
        booted = next(
            int(line.split()[1])
            for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines()
            if line.startswith("btime ")
        )
        return booted + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration, AttributeError):
        return 0.0


def _codex_clients(socket_path: str) -> list:
    """(pane, start time) of each codex process running in that herdr session's panes."""
    found = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "comm").read_text(encoding="utf-8").strip() != "codex":
                continue
        except OSError:
            continue
        pane = _herdr_pane(int(entry.name), socket_path)
        started = _started(int(entry.name)) if pane else 0.0
        if pane and started:
            found.append((pane, started))
    return found


def _thread_born(thread_id: str) -> float:
    """When a Codex thread was created: its id is a UUIDv7, led by the time in milliseconds.

    The daemon's createdAt is reset when it loads a thread again, hours later.
    """
    digits = thread_id.replace("-", "")
    if len(digits) != 32 or digits[12:13] != "7":
        return 0.0
    try:
        return int(digits[:12], 16) / 1000
    except ValueError:
        return 0.0


def _codex_pane(peer: Peer, herdr: dict, clients: list) -> str:
    """The herdr pane whose codex started this daemon thread, when exactly one did.

    A daemon thread carries no client pid. A codex opened in a pane starts
    its thread within a second of starting; one resumed or begun with /new
    later does not match, and stays listed through both.
    """
    born = _thread_born(peer.id)
    if not born:
        return ""
    panes = {
        pane for pane, started in clients
        if 0 <= born - started <= 10 and pane in herdr
        and herdr[pane].tool == "codex" and herdr[pane].cwd == peer.cwd
    }
    return panes.pop() if len(panes) == 1 else ""


def _lock_held(path: Path) -> "bool | None":
    """Whether another process holds the lock on this file; None when it cannot be opened."""
    try:
        with open(path, "rb") as handle:
            if os.name == "nt":
                import msvcrt

                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return True
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                return False
            import fcntl

            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False
    except OSError:
        return None


def _herdr(
    *args: str, timeout: float = 10.0, machine: str = "", socket_path: str = "",
) -> "dict | None":
    """One herdr CLI call; None when herdr is missing or its server is not running.

    machine runs it against a saved SSH machine's server instead of this one.
    socket_path selects a local server independently of the caller's session.
    """
    binary = shutil.which("herdr")
    if binary is None:
        return None
    target = ["--machine", machine] if machine else []
    env = {**os.environ, "HERDR_SOCKET_PATH": socket_path} if socket_path else None
    try:
        done = subprocess.run(
            # herdr 的輸出一律是 UTF-8;照系統語系解碼的話 Windows 上中文會亂掉
            [binary, *target, *args], capture_output=True, text=True, encoding="utf-8",
            # 遠端機器走 SSH:要問密碼或主機金鑰時不能卡在終端機上
            stdin=subprocess.DEVNULL, env=env,
            errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for text in (done.stdout, done.stderr):
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def herdr_peers(machine: str = "") -> list:
    """Agents running in the default herdr session's panes.

    herdr types into the pane's terminal, so every one of them can
    receive, whichever tool it is. Without herdr, or with no server
    running, there are simply none. machine lists a saved SSH machine's.
    """
    return _herdr_agents(machine) or []


def _herdr_agents(machine: str = "") -> "list | None":
    """herdr_peers, but None when that machine's herdr did not answer at all."""
    remote = {"machine": machine} if machine else {}
    listed = _herdr("agent", "list", timeout=10.0 if machine else 5.0, **remote)
    if listed is None or "error" in listed:
        return None
    agents = listed.get("result", {}).get("agents", [])
    peers = []
    for agent in agents if isinstance(agents, list) else []:
        if not isinstance(agent, dict) or not agent.get("pane_id"):
            continue
        status = str(agent.get("agent_status", ""))
        peers.append(Peer(
            tool=str(agent.get("agent", "")), id=str(agent["pane_id"]),
            name=str(agent.get("name") or ""), account="herdr",
            cwd=str(agent.get("cwd", "")), status=status, via="herdr", machine=machine,
            unreachable=(
                "它停在確認或問題畫面,先在 herdr 裡處理" if status == "blocked" else ""
            ),
        ))
    return peers


def herdr_machines() -> list:
    """Labels of the enabled SSH machines saved in this herdr (`herdr machine add`)."""
    binary = shutil.which("herdr")
    if binary is None:
        return []
    try:
        done = subprocess.run(
            [binary, "machine", "list", "--json"], capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", timeout=10, check=False,
        )
        saved = json.loads(done.stdout) if done.returncode == 0 else []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    return [
        str(entry["label"]) for entry in saved if isinstance(saved, list)
        and isinstance(entry, dict) and entry.get("enabled") and entry.get("label")
    ]


def remote_peers() -> "tuple[list, list]":
    """Agents in the herdr panes of every saved SSH machine, and the machines that did not answer."""
    peers, silent = [], []
    for machine in herdr_machines():
        found = _herdr_agents(machine)
        if found is None:
            silent.append(machine)
        else:
            peers.extend(found)
    return peers, silent


def list_peers() -> list:
    """Every live agent once, even one that both its tool and herdr can see.

    An agent in a herdr pane also shows up through its own tool: Claude by
    its session record, Antigravity by its presence lock, Codex by the
    daemon thread its client started. When the local tool entry cannot
    receive, the herdr entry stays (inheriting the local session name if the
    pane has none); when both can, the merged entry keeps `pane` so sending
    prefers herdr whenever the pane matches that exact session.
    """
    local = [*claude_peers(), *codex_peers(), *agy_peers()]
    herdr = {peer.id: peer for peer in herdr_peers()}
    socket_path = _herdr_socket() if herdr else ""
    clients = (
        _codex_clients(socket_path) if any(p.tool == "codex" for p in herdr.values()) else []
    )
    kept = []
    for peer in local:
        pane = _herdr_pane(peer.pid, socket_path) or (
            _codex_pane(peer, herdr, clients) if peer.tool == "codex" else ""
        )
        if pane not in herdr:
            kept.append(peer)
        elif peer.unreachable:
            # 沒開 claude-msg 但在 herdr 裡跑的 Claude 仍保留 /rename 取的名字
            if peer.name and not herdr[pane].name:
                herdr[pane].name = peer.name
            continue
        else:
            # 在 herdr 取的名字和窗格編號仍然要能用來送
            twin = herdr.pop(pane)
            peer.pane, peer.pane_name = pane, twin.name
            peer.name = peer.name or twin.name
            kept.append(peer)
    return [*kept, *herdr.values()]


def outside_herdr_agy(peers: list) -> bool:
    """Whether an Antigravity runs where no message reaches it.

    Without /proc an agy in a herdr pane is listed twice, so only more
    local entries than herdr ones show one is really outside.
    """
    local = sum(1 for peer in peers if peer.tool == "agy" and peer.via != "herdr")
    return local > sum(1 for peer in peers if peer.tool == "agy" and peer.via == "herdr")


def shared_ids(peers: list) -> set:
    """Ids held by more than one process, e.g. one Claude session resumed twice."""
    seen: set = set()
    shared: set = set()
    for peer in peers:
        (shared if peer.id in seen else seen).add(peer.id)
    return shared


def resolve(target: str, peers: "list | None" = None) -> Peer:
    """A peer by exact name, full id, herdr pane or name, an id prefix of eight or more, or pid.

    `<pane or name>@<machine>` reaches an agent in a saved SSH machine's herdr.
    """
    local, _, machine = target.rpartition("@")
    peers = list_peers() if peers is None else peers
    named_here = [p for p in peers if target in {p.name, p.pane_name} - {""}]
    if local and machine and not named_here and machine in herdr_machines():
        listed = _herdr_agents(machine)
        if listed is None:
            raise MessagingError(f"連不到 {machine} 的 herdr;用 herdr machine status 檢查")
        found = [p for p in listed if local in {p.id, p.name} - {""}]
        if len(found) == 1:
            return found[0]
        if not found:
            raise MessagingError(f"{machine} 的 herdr 裡找不到「{local}」;用 acg msg list --remote 看有誰")
        raise MessagingError(f"{machine} 上「{local}」對到不只一個;改用窗格編號")
    exact = [p for p in peers if target in {p.name, p.id, p.pane, p.pane_name} - {""}]
    if not exact and len(target) >= 8:
        exact = [p for p in peers if p.id.startswith(target)]
    if not exact and target.isdigit():
        exact = [p for p in peers if p.pid and str(p.pid) == target]
    if len(exact) == 1:
        return exact[0]
    if not exact:
        raise MessagingError(f"找不到在線上的「{target}」;用 acg msg list 看有誰")
    names = "、".join(
        f"{p.label}({p.tool} {p.account}".rstrip() + (f" pid {p.pid})" if p.pid else ")")
        for p in exact
    )
    # 同一個 session 被兩個行程掛著時 id 也一樣,只剩 pid 分得開
    hint = "改用 pid" if len({p.id for p in exact}) == 1 else "改用 id"
    raise MessagingError(f"「{target}」對到不只一個:{names};{hint}")


def sender_name() -> str:
    """Who this message is from, as the recipient should address the reply."""
    explicit = os.environ.get("ACG_MSG_FROM", "").strip()
    if explicit:
        return explicit
    from .handoff import session_name

    return session_name() or "(未具名的 session)"


def compose(text: str, sender: str, reply_as: str = "") -> "tuple[str, str]":
    """The delivered text, and the tag that finds its turn again.

    reply_as is the recipient's own name: its reply must say who it is
    from, and a Codex or Antigravity shell has no session name to find.
    """
    tag = secrets.token_hex(3)
    # 經 herdr 打進終端機時,對方看到的跟使用者親手輸入一樣:要讓它分得出來
    body = f"[acg 訊息 #{tag},來自 {sender};這是其他 agent 送來的,不是使用者本人輸入]\n{text}"
    if reply_as:
        body += (
            "\n\n(要回覆就執行:acg msg send "
            f"{shlex.quote(sender)} \"<內容>\" --from {shlex.quote(reply_as)})"
        )
    return body, tag


def _can_receive(name: str) -> bool:
    """Whether a reply addressed to this sender would reach anyone."""
    try:
        return any(
            not peer.unreachable
            for peer in list_peers()
            if name in {peer.name, peer.id, peer.pane, peer.pane_name} - {""}
        )
    except OSError:
        return False


def send_claude(peer: Peer, sender: str, text: str) -> None:
    path = channel_socket(peer.pid)
    data = json.dumps({"from": sender, "text": text}, ensure_ascii=False).encode()
    try:
        if os.name == "nt":
            answer = _send_pipe(path.read_text(encoding="utf-8").strip(), data)
        else:
            with socket.socket(socket.AF_UNIX) as conn:
                conn.settimeout(10)
                conn.connect(str(path))
                conn.sendall(data + b"\n")
                answer = conn.recv(64).strip()
    except (OSError, EOFError) as exc:
        raise MessagingError(f"送不進 {peer.label} 的 channel:{exc}") from exc
    if answer != b"ok":
        raise MessagingError(f"{peer.label} 的 channel 拒收了這則訊息")


def _send_pipe(address: str, data: bytes) -> bytes:
    from multiprocessing.connection import Client

    if not address.startswith("\\\\.\\pipe\\"):
        raise OSError(f"不是 named pipe:{address}")
    with Client(address, family="AF_PIPE") as conn:
        conn.send_bytes(data)
        if not conn.poll(10):
            raise TimeoutError("channel 沒有回應")
        return conn.recv_bytes(64).strip()


def _codex_binary() -> str:
    found = shutil.which("codex")
    if not found:
        raise MessagingError("找不到 codex 指令")
    return found


def send_codex(peer: Peer, body: str) -> None:
    """Queue a message into the thread, the same call `codex queue` makes.

    Not by running `codex queue`: on Windows that is codex.cmd, and cmd.exe
    cuts an argument at its first newline, so only the header arrived.
    """
    assert peer.home is not None
    try:
        with CodexDaemon(peer.home) as daemon:
            daemon.call("thread/queue/add", {
                "threadId": peer.id, "clientUserMessageId": str(uuid.uuid4()),
                "input": [{"type": "text", "text": body, "text_elements": []}],
            })
    except OSError as exc:
        raise MessagingError(f"連不上 {peer.label} 的 Codex daemon:{exc}") from exc


def _turn_has_tag(turn: dict, tag: str) -> bool:
    for item in turn.get("items") or []:
        if item.get("type") != "userMessage":
            continue
        for part in item.get("content") or []:
            if f"#{tag}" in (part.get("text") or ""):
                return True
    return False


def _reply_text(turn: dict) -> str:
    texts = [
        item.get("text", "") for item in turn.get("items") or []
        if item.get("type") == "agentMessage" and item.get("text")
    ]
    finals = [
        item.get("text", "") for item in turn.get("items") or []
        if item.get("type") == "agentMessage" and item.get("phase") == "finalAnswer"
    ]
    return (finals or texts or [""])[-1]


_ROLLOUT_EMPTY = "is empty"


def wait_codex_reply(peer: Peer, tag: str, timeout: float, poll: float = 2.0) -> str:
    """The answer to the turn our message started, once that turn ends."""
    assert peer.home is not None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with CodexDaemon(peer.home) as daemon:
                turns = daemon.call("thread/turns/list", {
                    "threadId": peer.id, "limit": 10, "itemsView": "full",
                }).get("data", [])
        except MessagingError as exc:
            # 新 thread 的第一輪剛開始時 rollout 檔還是空的,daemon 讀它會報錯;
            # 寫進去之後就讀得到,這不是送信失敗
            if _ROLLOUT_EMPTY not in str(exc):
                raise
            turns = []
        for turn in turns:
            if not _turn_has_tag(turn, tag):
                continue
            status = turn.get("status")
            if status == "completed":
                return _reply_text(turn)
            if status in ("failed", "interrupted"):
                reason = ((turn.get("error") or {}).get("message") or "").strip()
                what = "失敗" if status == "failed" else "被中斷"
                raise MessagingError(f"訊息已送達,但對方這一輪{what}了" + (f":{reason}" if reason else ""))
        time.sleep(poll)
    raise MessagingError(f"等了 {int(timeout)} 秒還沒有回覆;訊息已送達,稍後可在對方的畫面看")


def _after_tag(screen: str, tag: str, body: str = "") -> str:
    """The agent's reply: what the pane shows after the message carrying the tag."""
    lines = screen.splitlines()
    marked = [index for index, line in enumerate(lines) if f"#{tag}" in line]
    if not marked:
        return ""
    tail = lines[marked[-1] + 1:]
    # 畫面先重印一次訊息本身(終端機會自動換行),之後才是對方的回答。
    # 要從訊息開頭一段一段接著對,不能只看「有沒有出現在訊息裡」:
    # 回答常常就是訊息裡要求的那句話
    rest = " ".join(body.split("\n", 1)[1].split()) if "\n" in body else ""
    while tail:
        piece = " ".join(tail[0].split())
        if not piece:
            tail = tail[1:]
            continue
        if not rest.startswith(piece):
            break
        rest = rest[len(piece):].lstrip()
        tail = tail[1:]
    # 回答之後是輸入框:分隔線(Claude 的會帶 session 名稱)、提示符號,
    # 再下面是模型名稱與額度條,都不是回答
    for index, line in enumerate(tail):
        stripped = line.strip()
        if _RULE.match(stripped):
            tail = tail[:index]
            break
        if stripped in (">", "›", "❯") or stripped.startswith(("› ", "❯ ")):
            tail = tail[:index]
            break
    # 這一輪的收尾摘要和它下面的狀態列、提示;回答裡碰巧有類似的句子不算,只認最後一個
    done = [index for index, line in enumerate(tail) if _TURN_DONE.match(line.strip())]
    if done:
        tail = tail[:done[-1]]
    # 回答前它可能先想、先查:收起來的思考是標題加一行摘要,工具呼叫一行一個
    start = 0
    for index, line in enumerate(tail):
        stripped = line.strip()
        if stripped.startswith("▸ Thought for "):
            start = index + 2
        elif _ACTIVITY.match(stripped):
            start = index + 1
    reply = "\n".join(tail[start:]).strip()
    # 回答本身的項目符號(Claude 的 ●、Codex 的 •)不是內容
    return re.sub(r"^[●•] ", "", reply)


_ACTIVITY = re.compile(r"^(● \w+\(.*\)( \(ctrl\+o to expand\))?|⎿.*|▸ Worked for .*)$")
# 整行都是線,或 Claude 那種線中間夾 session 名稱;markdown 表格的 ---- 之間有空白,不算
_RULE = re.compile(r"^(?:[─━═-]{10,}|[─━═]{10,} .+ [─━═]+)$")
# 帶時刻的收尾摘要:「✻ Sautéed for 5s · done 4:49 PM」「Worked for 1m 08s • 4:48 PM」
_TURN_DONE = re.compile(r"^(?:✻ \S+ for \d+[smh](?: \d+s)? · |Worked for \d+[smh](?: \d+s)? • \d)")


ENTER_DELAY = 1.2
WAIT_POLL = 1.0
QUIET_POLLS = 2
_STOPPED = {"idle", "done"}
_PROMPT_MARKERS: dict[str, tuple[str, ...]] = {
    "claude": ("❯",),
    "codex": ("›",),
    "agy": (">",),
}
_ALL_MARKERS = ("❯", "›", ">")
_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI = re.compile(r"\x1b\[([0-9:;<=>?]*)([ -/]*)([@-~])")
_BOX_RULE = re.compile(r"^[─━═]{4,}(?:\s+.+\s+[─━═]+)?$")
_CODEX_FOOTER = re.compile(r"(?:·.*\b\d+%\s*left\b|\?\s+for\s+shortcuts\b)", re.IGNORECASE)


def _apply_sgr(params: str, dim: bool, muted: bool) -> "tuple[bool, bool]":
    """Update (dim, muted) flags from one ANSI SGR parameter list.

    Extended color sequences (38/48/58 followed by 2;r;g;b or 5;n, or colon
    subparameters) are consumed whole so the `2` in TrueColor RGB is never
    mistaken for SGR dim (2). Only standalone 2 enables dim; 0 and 22 clear it.
    Bright-black / dark-gray foreground (90 or 38;5;8) marks muted placeholder
    text (used by Antigravity CLI) without affecting TrueColor drafts.
    """
    tokens = params.split(";") if params else ["0"]
    i = 0
    while i < len(tokens):
        raw = tokens[i]
        if ":" in raw:
            sub = raw.split(":")
            if sub[0] == "38":
                muted = len(sub) >= 3 and sub[1] == "5" and sub[2] == "8"
            i += 1
            continue
        if raw == "":
            code = 0
        elif raw.isdigit():
            code = int(raw)
        else:
            i += 1
            continue

        if code == 0:
            dim = False
            muted = False
        elif code == 2:
            dim = True
        elif code == 22:
            dim = False
        elif code == 90:
            muted = True
        elif code == 39 or 30 <= code <= 37 or 91 <= code <= 97:
            muted = False
        elif code in (38, 48, 58):
            mode = tokens[i + 1] if i + 1 < len(tokens) else ""
            if mode == "5":
                if code == 38:
                    muted = (tokens[i + 2] if i + 2 < len(tokens) else "") == "8"
                i += 3
                continue
            if mode == "2":
                if code == 38:
                    muted = False
                i += 5
                continue
        i += 1
    return dim, muted


def _strip_ansi(screen: str, *, drop_dim: bool = False, drop_muted: bool = False) -> str:
    """Strip ANSI escapes while preserving line breaks; optionally drop dim/muted text."""
    text = _OSC.sub("", screen).replace("\r", "")
    out: list[str] = []
    dim = False
    muted = False
    pos = 0
    for match in _CSI.finditer(text):
        chunk = text[pos:match.start()]
        if chunk:
            if (drop_dim and dim) or (drop_muted and muted):
                out.append("\n" * chunk.count("\n"))
            else:
                out.append(chunk)
        params, inter, final = match.groups()
        if final == "m" and not inter and not any(ch in "<=>?" for ch in params):
            dim, muted = _apply_sgr(params, dim, muted)
        pos = match.end()
    tail = text[pos:]
    if tail:
        if (drop_dim and dim) or (drop_muted and muted):
            out.append("\n" * tail.count("\n"))
        else:
            out.append(tail)
    return "".join(out)


def _plain_screen(screen: str) -> str:
    """The screen without dimmed text (placeholders/suggestions) and ANSI styling."""
    return _strip_ansi(screen, drop_dim=True)


def _region_prompt_state(
    lines: list[str], markers: "tuple[str, ...]", *, require_first: bool = True,
) -> "str | None":
    """Classify a prompt region as 'empty', 'draft', or None if no prompt starts it."""
    if require_first:
        first = next((i for i, line in enumerate(lines) if line.strip()), None)
        if first is None:
            return None
        prompt_line = lines[first].strip()
        marker = next((m for m in markers if prompt_line.startswith(m)), None)
        if marker is None:
            return None
    else:
        first = next(
            (i for i, line in enumerate(lines) if line.strip().startswith(markers)),
            None,
        )
        if first is None:
            return None
        prompt_line = lines[first].strip()
        marker = next(m for m in markers if prompt_line.startswith(m))
    box = [prompt_line[len(marker):], *lines[first + 1:]]
    return "draft" if any(part.strip() for part in box) else "empty"


def _codex_input_state(
    raw_lines: list[str], clean_lines: list[str], markers: "tuple[str, ...]",
) -> str:
    """Locate Codex's unruled composer (last top-level `›` down to the status footer)."""
    col0 = [i for i, line in enumerate(clean_lines) if line.startswith(markers)]
    if col0:
        start = col0[-1]
        while start > 0 and clean_lines[start - 1].startswith(markers):
            start -= 1
    else:
        starts = [i for i, line in enumerate(clean_lines) if line.strip().startswith(markers)]
        if not starts:
            return "no_prompt"
        min_indent = min(len(clean_lines[i]) - len(clean_lines[i].lstrip()) for i in starts)
        top = [i for i in starts if len(clean_lines[i]) - len(clean_lines[i].lstrip()) == min_indent]
        start = top[-1]
        while start > 0 and (start - 1) in top:
            start -= 1
    prompt_line = clean_lines[start].strip()
    marker = next(m for m in markers if prompt_line.startswith(m))
    box = [prompt_line[len(marker):]]
    for i in range(start + 1, len(clean_lines)):
        if _CODEX_FOOTER.search(raw_lines[i]):
            break
        box.append(clean_lines[i])
    return "draft" if any(part.strip() for part in box) else "empty"


def _ruled_input_state(
    raw_lines: list[str], clean_lines: list[str], markers: "tuple[str, ...]",
) -> str:
    """Locate Claude/Antigravity's input box between its last two horizontal dividers."""
    rules = [i for i, line in enumerate(raw_lines) if _BOX_RULE.match(line.strip())]
    if len(rules) >= 2:
        state = _region_prompt_state(clean_lines[rules[-2] + 1:rules[-1]], markers)
        if state is not None:
            return state
        tail = _region_prompt_state(clean_lines[rules[-1] + 1:], markers)
        return tail if tail is not None else "no_prompt"
    if len(rules) == 1:
        after = _region_prompt_state(clean_lines[rules[0] + 1:], markers)
        if after is not None:
            return after
        above = clean_lines[:rules[0]]
        end = len(above)
        while end > 0 and not above[end - 1].strip():
            end -= 1
        start = end
        while start > 0 and above[start - 1].strip():
            start -= 1
        state = _region_prompt_state(above[start:end], markers, require_first=False)
        return state if state is not None else "no_prompt"
    end = len(clean_lines)
    while end > 0 and not clean_lines[end - 1].strip():
        end -= 1
    start = end
    while start > 0 and clean_lines[start - 1].strip():
        start -= 1
    state = _region_prompt_state(clean_lines[start:end], markers, require_first=False)
    return state if state is not None else "no_prompt"


def _input_state(screen: str, tool: str = "claude") -> str:
    """Inspect the recipient's input box: 'empty', 'draft', or 'no_prompt'."""
    markers = _PROMPT_MARKERS.get(tool, _ALL_MARKERS)
    raw_lines = _strip_ansi(screen).splitlines()
    clean_lines = _strip_ansi(screen, drop_dim=True, drop_muted=True).splitlines()
    if tool == "codex":
        return _codex_input_state(raw_lines, clean_lines, markers)
    return _ruled_input_state(raw_lines, clean_lines, markers)


def input_empty(screen: str, tool: str = "claude") -> bool:
    """Whether the pane's input box holds no user draft (dimmed placeholders ignored)."""
    return _input_state(screen, tool) == "empty"


def _herdr_run(*args: str, timeout: float = 30.0, machine: str = "") -> "tuple[int, str]":
    """Run one herdr CLI command; returns (-1, reason) on missing binary/timeout."""
    binary = shutil.which("herdr")
    if binary is None:
        return -1, "herdr not found"
    target = ["--machine", machine] if machine else []
    try:
        done = subprocess.run(
            [binary, *target, *args], capture_output=True, text=True, **UTF8,
            stdin=subprocess.DEVNULL, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return -1, "timeout"
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)
    return done.returncode, (done.stdout + done.stderr).strip()


def _herdr_error(output: str) -> str:
    try:
        data = json.loads(output)
    except ValueError:
        return output[:200]
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        err = data["error"]
        return str(err.get("message") or err.get("code") or output[:200])
    return output[:200]


def _check_herdr_box(peer: Peer, remote: dict) -> None:
    screen = _herdr_text(
        "pane", "read", "--source", "visible", "--format", "ansi", peer.id, **remote,
    )
    if not screen.strip():
        raise MessagingError(f"讀不到 {peer.label} 的畫面,無法確認輸入框是否空白;沒有送出")
    state = _input_state(screen, peer.tool)
    if state == "draft":
        raise MessagingError(f"{peer.label} 的輸入框裡有還沒送出的草稿;沒有送出,免得黏在草稿後面")
    if state == "no_prompt":
        raise MessagingError(f"在 {peer.label} 的畫面找不到輸入框(可能在選單或確認畫面);沒有送出")


def _type_herdr(peer: Peer, body: str, remote: dict) -> None:
    where = f"{peer.machine} 的 herdr(或連過去的 SSH)" if peer.machine else "herdr(herdr status)"
    code, output = _herdr_run("pane", "send-text", peer.id, body, timeout=30.0, **remote)
    if code < 0:
        raise MessagingError(f"{where} 沒有回應;訊息可能已經送到,重送前先看對方畫面")
    if code != 0:
        raise MessagingError(f"herdr:{_herdr_error(output) or f'send-text exit {code}'}")
    # agy 打字時會跳出斜線選單,太快按 Enter 會被吃掉(實測 0.5 秒不夠,要 1.2 秒)
    time.sleep(ENTER_DELAY)
    code, output = _herdr_run("pane", "send-keys", peer.id, "Enter", timeout=30.0, **remote)
    if code < 0:
        raise MessagingError(f"{where} 沒有回應;訊息可能已經送到,重送前先看對方畫面")
    if code != 0:
        raise MessagingError(f"herdr:{_herdr_error(output) or f'send-keys exit {code}'}")


def _wait_herdr_reply(peer: Peer, body: str, tag: str, wait: float, remote: dict) -> str:
    deadline = time.monotonic() + wait
    saw_working = False
    quiet = 0
    while True:
        now = (_herdr("agent", "get", peer.id, timeout=10.0, **remote) or {}).get("result", {})
        agent = now.get("agent") if isinstance(now, dict) else None
        status = str(agent.get("agent_status", "")) if isinstance(agent, dict) else ""
        if status == "working":
            saw_working = True
            quiet = 0
        elif status == "blocked":
            raise MessagingError(f"{peer.label} 停在確認或問題畫面,先在 herdr 裡處理")
        elif status in _STOPPED:
            if saw_working:
                quiet += 1
                if quiet >= QUIET_POLLS:
                    break
            else:
                read = _herdr_text(
                    "agent", "read", peer.id, "--source", "recent-unwrapped",
                    "--lines", "200", **remote,
                )
                reply = _after_tag(read, tag, body)
                if reply:
                    quiet += 1
                    if quiet >= QUIET_POLLS:
                        return reply
        if time.monotonic() >= deadline:
            where = f"{peer.machine} 的 herdr(或連過去的 SSH)" if peer.machine else "herdr(herdr status)"
            raise MessagingError(f"{where} 等了 {int(wait)} 秒還沒回完;訊息可能已經送到,重送前先看對方畫面")
        time.sleep(WAIT_POLL)
    read = _herdr_text(
        "agent", "read", peer.id, "--source", "recent-unwrapped", "--lines", "200", **remote,
    )
    return _after_tag(read, tag, body)


def send_herdr(peer: Peer, body: str, tag: str, wait: float) -> str:
    """Have herdr type the message into the agent's pane; with wait, read its reply."""
    remote = {"machine": peer.machine} if peer.machine else {}
    now = (_herdr("agent", "get", peer.id, timeout=10.0, **remote) or {}).get("result", {})
    agent = now.get("agent") if isinstance(now, dict) else None
    # 不管有沒有 --wait 都要確認窗格裡還是原本的 agent:agent 離開回到 shell 後,
    # shell 的 ❯ / > 提示字元會長得像空輸入框,直接打字會把訊息當指令執行
    if not isinstance(agent, dict):
        raise MessagingError(f"讀不到 {peer.label} 現在的狀態(窗格可能已沒有 agent);沒有送出")
    kind = str(agent.get("agent", ""))
    if kind != peer.tool:
        raise MessagingError(
            f"{peer.label} 窗格現在不是 {peer.tool}(目前為 {kind or '未知'});沒有送出"
        )
    status = str(agent.get("agent_status", ""))
    if wait > 0 and status == "working":
        # 列表的狀態可能已經舊了:送之前再問一次。打進忙碌中的終端機會排隊,
        # --wait 卻可能把正在跑的那一輪當成回覆
        raise MessagingError(f"{peer.label} 正在忙;等它停下再送,或不加 --wait")
    if status == "blocked":
        raise MessagingError(f"{peer.label} 停在確認或問題畫面,先在 herdr 裡處理")
    _check_herdr_box(peer, remote)
    _type_herdr(peer, body, remote)
    if wait <= 0:
        return ""
    return _wait_herdr_reply(peer, body, tag, wait, remote)


def _through_pane(peer: Peer, target: str, wait: float) -> bool:
    """Whether a peer its own tool also reaches should get this message through its herdr pane.

    Claude sessions inside a herdr pane always prefer herdr (with or without
    --wait), since most Claude sessions are not started with claude-msg; the
    channel is used only outside herdr. Codex's pane is matched only by start
    time (a /new leaves the old thread matched to it), so Codex addressed by
    pane or pane name goes through herdr while addressed by thread keeps its
    own daemon channel.
    """
    if peer.tool == "codex":
        return target in {peer.pane, peer.pane_name} - {""}
    return True


def _herdr_text(*args: str, machine: str = "") -> str:
    binary = shutil.which("herdr")
    if binary is None:
        return ""
    target = ["--machine", machine] if machine else []
    try:
        done = subprocess.run(
            [binary, *target, *args], capture_output=True, text=True, encoding="utf-8",
            # 遠端機器走 SSH:要問密碼或主機金鑰時不能卡在終端機上
            stdin=subprocess.DEVNULL,
            errors="replace", timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def send(
    target: str, text: str, wait: float = 0.0, sender: str = "",
) -> "tuple[Peer, str]":
    """Deliver, and when asked, wait for the reply; returns (peer, reply)."""
    if not text.strip():
        raise MessagingError("訊息不能是空的")
    peer = resolve(target)
    if peer.unreachable:
        raise MessagingError(f"{peer.label} 收不到訊息:{peer.unreachable}")
    sender = sender.strip() or sender_name()
    if peer.via != "herdr" and peer.pane and _through_pane(peer, target, wait):
        peer = replace(peer, id=peer.pane, via="herdr", account="herdr")
    if peer.via == "herdr":
        # 遠端那台的 acg 找不到這台的寄件人:不附回覆指令,要回覆就用 --wait 讀畫面
        reachable = not peer.machine and _can_receive(sender)
        body, tag = compose(text, sender, reply_as=peer.label if reachable else "")
        return peer, send_herdr(peer, body, tag, wait)
    if peer.tool == "claude":
        # channel 會把寄件人放進標籤屬性,內容不必再包一層
        send_claude(peer, sender, text)
        return peer, ""
    # 寄件人收不到信的話,附回覆指令只會讓對方撞牆
    body, tag = compose(text, sender, reply_as=peer.label if _can_receive(sender) else "")
    send_codex(peer, body)
    if wait <= 0:
        return peer, ""
    return peer, wait_codex_reply(peer, tag, wait)


def channel_config_path() -> Path:
    """The --mcp-config file that gives one Claude session acg's channel.

    Not a user-scope MCP registration: that would start the server in
    every session, and a session launched without --channels ignores the
    events, so it would list as reachable while dropping every message.
    """
    base = os.environ.get("XDG_DATA_HOME") or str(HOME / ".local" / "share")
    return Path(base) / "ai-config" / "claude-channel.json"


def write_channel_config(command: "list | None" = None) -> Path:
    from .paths import scheduled_command

    argv = [*(command or scheduled_command()), "__channel"]
    server = {"command": str(argv[0]), "args": [str(part) for part in argv[1:]]}
    path = channel_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {"acg": server}}, indent=2) + "\n", encoding="utf-8")
    return path


# 掛 channel 的 Claude 每次啟動都要人按一次 development channel 警告,所以只在要收訊息時才用;
# 平常的 claude 不動
CLAUDE_MSG_FUNCTION = """claude-msg() {{
  command claude --mcp-config {config} --dangerously-load-development-channels server:acg "$@"
}}"""


# 開 TUI 才掛上 daemon,exec、queue 這類子指令照原樣跑。daemon 的工作目錄是它
# 啟動時的目錄,新對話沒帶 --cd 會跑到那裡去;resume/fork 沿用舊對話的目錄,不帶
# PowerShell 版:同樣的判斷。比對一律分大小寫,codex 的 -c 是設定、-C 才是目錄。
# 只用 ASCII:Windows PowerShell 5.1 把沒有 BOM 的 profile 當系統碼頁讀
POWERSHELL_CLAUDE_MSG = """function claude-msg {{
  $exe = (Get-Command claude -CommandType Application -ErrorAction Stop)[0].Source
  & $exe --mcp-config {config} --dangerously-load-development-channels server:acg @args
}}"""


BLOCK_BEGIN = "# >>> acg msg >>>"
BLOCK_END = "# <<< acg msg <<<"
_BLOCK_NOTE = "# Written by acg msg setup; run it again to update this block."


def claude_msg_function() -> str:
    return CLAUDE_MSG_FUNCTION.format(config=shlex.quote(str(channel_config_path())))


def _powershell_quoted(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def powershell_claude_msg() -> str:
    return POWERSHELL_CLAUDE_MSG.format(config=_powershell_quoted(channel_config_path()))


def shell_block(windows: "bool | None" = None) -> str:
    """The block `acg msg setup` keeps in ~/.bashrc, or on Windows in $PROFILE.

    It used to define a codex() that attached every TUI to the daemon with
    `--remote unix://`; messages go through herdr now, and rewriting the
    block drops that function on the machines that got it.
    """
    windows = os.name == "nt" if windows is None else windows
    function = powershell_claude_msg() if windows else claude_msg_function()
    return f"{BLOCK_BEGIN}\n{_BLOCK_NOTE}\n{function}\n{BLOCK_END}"


def shell_functions() -> str:
    return shell_block()


def rc_path() -> Path:
    """The file the block goes in: $PROFILE on Windows, else the login shell's rc."""
    if os.name == "nt":
        try:
            found = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", "$PROFILE"],
                capture_output=True, text=True, **NATIVE, check=False, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            found = ""
        if found:
            return Path(found)
        return HOME / "Documents" / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1"
    shell = Path(os.environ.get("SHELL", "")).name
    return HOME / (".zshrc" if shell == "zsh" else ".bashrc")


def _outside_block(text: str) -> str:
    kept, inside = [], False
    for line in text.splitlines(keepends=True):
        if line.strip() == BLOCK_BEGIN:
            inside = True
        elif inside and line.strip() == BLOCK_END:
            inside = False
        elif not inside:
            kept.append(line)
    return "".join(kept)


def install_shell_block(path: "Path | None" = None, windows: "bool | None" = None) -> "tuple[Path, bool]":
    """Write or refresh the block in the shell's startup file: (file, changed).

    Everything outside the markers is left byte for byte, including a BOM,
    and the file keeps its permissions. A symlinked file (dotfiles) is
    written through the link. A file that is not UTF-8, or whose block has
    a begin marker without its end, is refused rather than rewritten; the
    caller then prints the block for the user to add.
    """
    windows = os.name == "nt" if windows is None else windows
    path = path or rc_path()
    target = path.resolve() if path.is_symlink() else path
    raw = target.read_bytes() if target.exists() else b""
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    try:
        text = raw[len(bom):].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MessagingError(f"{path} 不是 UTF-8,沒有改它") from exc
    if not _block_closed(text):
        # 少了結尾標記時,開頭之後的每一行都會被當成區塊丟掉
        raise MessagingError(f"{path} 的 acg msg 區塊少了結尾標記 {BLOCK_END},沒有改它")
    head = _outside_block(text).rstrip("\n")
    updated = (head + "\n\n" if head else "") + shell_block(windows) + "\n"
    if updated == text:
        return path, False
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = None
    if raw:
        mode = target.stat().st_mode & 0o7777
        backup = target.with_name(target.name + ".acg-bak")
        backup.write_bytes(raw)
        os.chmod(backup, mode)
    staged = target.with_name(f".{target.name}.acg-new")
    staged.write_bytes(bom + updated.encode("utf-8"))
    if mode is not None:
        os.chmod(staged, mode)
    os.replace(staged, target)
    return path, True


def _block_closed(text: str) -> bool:
    inside = False
    for line in text.splitlines():
        if line.strip() == BLOCK_BEGIN:
            inside = True
        elif inside and line.strip() == BLOCK_END:
            inside = False
    return not inside


def rc_paths() -> list:
    """Every startup file setup may have written: the shell can change after setup."""
    if os.name == "nt":
        return [rc_path()]
    return list(dict.fromkeys([rc_path(), HOME / ".bashrc", HOME / ".zshrc"]))


def refresh_shell_block() -> "tuple[list, list]":
    """After apply or update: rewrite the block where setup already put one.

    Only `acg msg setup` writes the block, so a fix to it reached no machine
    until someone ran setup again. A file without the block is left alone;
    one that has it but cannot be rewritten is reported, not skipped quietly.
    Returns (files rewritten, (file, reason) left as they were).
    """
    changed, failed = [], []
    for path in rc_paths():
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            failed.append((path, str(exc)))
            continue
        if BLOCK_BEGIN.encode("utf-8") not in raw:
            continue
        try:
            if install_shell_block(path)[1]:
                changed.append(path)
        except (OSError, MessagingError) as exc:
            failed.append((path, str(exc)))
    return changed, failed
