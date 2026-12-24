"""A fake herdr at the subprocess boundary, for flows that type into panes.

Tests that patch one module's private `_agent` or `_type` stop testing
anything once the code moves; this fake answers the `herdr` argv the code
actually runs, keeps a small model of each pane (agent or shell, status,
draft, the conversation the agent really holds), and records every key that
reached a pane. Time is a fake clock so poll loops finish instantly.
"""

import itertools
import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field

BINARY = "/fake/bin/herdr"
SOCKET = "/fake/herdr.sock"
RULE = "─" * 20
_RESUME = re.compile(
    r"(?:^|\s)(?:claude -r (?P<claude>\S+)|codex resume (?P<codex>\S+)"
    r"|agy (?:--no-server )?--conversation=(?P<agy>\S+))"
)
# 不接回、開全新對話的啟動指令(換新版重開用)
_FRESH = re.compile(
    r"^(?:\w+=(?:'[^']*'|\S+)\s+)*(?:command\s+)?(?P<kind>claude|codex|agy)(?P<rc>\s+--rc)?(?:\s+--no-server)?\s*$"
)
_ENV = re.compile(r"\b(CODEX_HOME|CODEX_SQLITE_HOME|HOME)=('[^']*'|\S+)")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.01)


_CHANGES = itertools.count(1)


@dataclass
class Pane:
    id: str
    kind: "str | None" = None          # running agent kind; None = bare shell
    status: str = "idle"
    session: str = ""                  # what herdr reports as agent_session (a hint)
    real: str = ""                     # the conversation the agent process really holds
    pid: int = 0
    draft: str = ""
    cwd: str = "/work"
    terminal: str = "term_1"
    shell_pid: int = 50
    shell_name: str = "bash"
    registered: bool = True            # False: process runs but herdr has not seen it yet
    env: dict = field(default_factory=dict)
    recent: list = field(default_factory=list)
    overlay: int = -1                  # Codex /status tab index; -1 = closed
    pager: bool = False                # agy's scrollable panel (quota/usage): eats typing, esc closes
    name: str = ""
    label: str = ""
    tab: str = "w1:t1"
    bridge: str = ""                   # Claude remote-control bridge id
    cmdline: str = ""                  # `codex resume <id>` the process was launched with
    screen_override: "Callable[[Pane], str] | None" = None
    scrollback: str = ""               # older transcript text still visible above the UI
    background: list = field(default_factory=list)  # Claude's running background work, e.g. "shell · sleep 300"
    exit_dialog: bool = False          # Claude's "Background work is running" question is open

    def __setattr__(self, name: str, value: object) -> None:
        if name == "status" and (getattr(self, "status", None) != value or "seq" not in vars(self)):
            object.__setattr__(self, "seq", next(_CHANGES))   # herdr 全部窗格共用一個流水號
        object.__setattr__(self, name, value)


class FakeHerdr:
    """Answers herdr argv; scenario hooks may change what a submit does."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.panes: dict[str, Pane] = {}
        self.typed: list[tuple[str, str]] = []      # (pane, text) per send-text
        self.keys: list[tuple[str, str]] = []       # (pane, key) per send-keys
        self.redrawn: list[int] = []                # pids told their window changed
        self.submitted: list[tuple[str, str]] = []  # (pane, line) per Enter
        self.argv: list[list[str]] = []
        self.down = False                           # herdr unreachable
        self.process_info_down = False
        self.queries_down = False                   # herdr stops answering queries; sends still land
        self.on_submit: Callable[[Pane, str], bool] | None = None
        self.next_pid = 1000
        self.next_shell_pid = 50
        self.dead: set[int] = set()
        self.resume_status = "idle"
        self.fresh_starts = True                    # False: a fresh launch never comes up
        self.fresh_session = "01a25546-2222-7222-82c9-0d01f4b0fffe"
        self.caller = ""

    # ── scenario helpers ──────────────────────────────────────
    def add(self, pane_id: str, **kwargs) -> Pane:
        if "shell_pid" not in kwargs:
            kwargs["shell_pid"] = self.next_shell_pid
            self.next_shell_pid += 1
        pane = Pane(pane_id, **kwargs)
        if pane.kind and not pane.pid:
            pane.pid = self._new_pid()
        self.panes[pane_id] = pane
        return pane

    def windows_parents(self) -> dict[int, int]:
        parents = {p.shell_pid: 20 for p in self.panes.values()}
        for p in self.panes.values():
            if p.kind and p.pid:
                parents[p.pid] = p.shell_pid
        return parents

    def _new_pid(self) -> int:
        self.next_pid += 1
        return self.next_pid

    def alive(self, pid: int) -> bool:
        return pid > 0 and pid not in self.dead and any(
            p.pid == pid and p.kind for p in self.panes.values()
        )

    def pane_pid(self, pane_id: str, kind, **_kw) -> "int | None":
        pane = self.panes.get(pane_id)
        name = kind if isinstance(kind, str) else kind.name
        if pane is None or pane.kind != name or not pane.pid:
            return None
        return pane.pid

    def typed_lines(self, pane_id: str = "") -> list[str]:
        return [line for p, line in self.submitted if not pane_id or p == pane_id]

    # ── herdr behaviour ───────────────────────────────────────
    def _agent_record(self, pane: Pane) -> dict:
        record = {
            "agent": pane.kind, "agent_status": pane.status, "pane_id": pane.id,
            "cwd": pane.cwd, "foreground_cwd": pane.cwd, "terminal_id": pane.terminal,
            "tab_id": pane.tab, "workspace_id": "w1", "state_change_seq": pane.seq,
        }
        if pane.session:
            record["agent_session"] = {"kind": "id", "value": pane.session}
        if pane.name:
            record["name"] = pane.name
        return record

    def _pane_record(self, pane: Pane) -> dict:
        record = {
            "pane_id": pane.id, "terminal_id": pane.terminal, "tab_id": pane.tab,
            "workspace_id": "w1", "cwd": pane.cwd, "foreground_cwd": pane.cwd,
            "label": pane.label,
        }
        if pane.kind and pane.registered:
            record.update({"agent": pane.kind, "agent_status": pane.status})
            if pane.session:
                record["agent_session"] = {"kind": "id", "value": pane.session}
        return record

    def screen(self, pane: Pane) -> str:
        if pane.screen_override is not None:
            return pane.screen_override(pane)
        return pane.scrollback + self._ui(pane)

    def _ui(self, pane: Pane) -> str:
        if pane.kind == "codex" and pane.overlay >= 0:
            lines = [">_ Session status", " Overview   Configuration   Session"]
            if pane.overlay >= 2:
                lines.append(f"  Session:             {pane.real}")
            lines.append("  ←/→ tabs · ↑/↓/j/k select · esc close")
            return "\n".join(lines) + "\n"
        if pane.kind == "codex":
            box = pane.draft or "\x1b[2mAsk Codex to do anything\x1b[0m"
            return f"• ready\n\n› {box}\n\n  gpt · 90% left · {pane.cwd}\n"
        if pane.kind == "claude" and pane.exit_dialog:
            # Claude 2.1.353 的原樣(實測):有背景工作時 /exit 停在這裡
            work = "\n".join(f"  {item}" for item in pane.background)
            return (
                f"{RULE}\n  Background work is running\n  The following will stop when you exit:\n\n"
                f"{work}\n\n  ❯ 1. Exit and stop tasks\n    2. Move to background and exit\n"
                "    3. Stay\n\n  enter to confirm · esc to cancel\n"
            )
        if pane.kind == "claude":
            banner = "remote-control is active\n" if pane.bridge else ""
            shells = sum(1 for item in pane.background if item.startswith("shell"))
            footer = (
                f"  ⏸ manual mode on · {shells} shell{'s' if shells > 1 else ''} · ↓ to manage\n"
                if shells else ""
            )
            return f"{banner}{RULE}\n❯ {pane.draft}\n{RULE}\n{footer}"
        if pane.kind == "agy" and pane.pager:
            return ("GEMINI MODELS\n  Weekly Limit Remaining\n"
                    "  ↑/↓ Scroll · pgup/pgdown Page · ctrl+end Bottom · ctrl+home Top · esc Close\n"
                    "Gemini 4 Neon (XHigh) | v1.5.28\n░░░░░▓▓▓▓▓ 51% left\n")
        if pane.kind == "agy":
            return f"{RULE}\n> {pane.draft}\n{RULE}\n"
        return "\n".join([*pane.recent[-5:], f"$ {pane.draft}"]) + "\n"

    def _submit(self, pane: Pane) -> None:
        line, pane.draft = pane.draft, ""
        self.submitted.append((pane.id, line))
        if self.on_submit is not None and self.on_submit(pane, line):
            return
        default_submit(self, pane, line)

    def _keys(self, pane: Pane, key: str) -> None:
        self.keys.append((pane.id, key))
        if pane.kind == "claude" and pane.exit_dialog:
            # 確認框開著時:esc 等於 Stay;這個假 herdr 不接受其他選項(acg 不該選)
            if key in ("Esc", "esc", "Escape"):
                pane.exit_dialog = False
                pane.status = "idle"
            return
        if pane.kind == "agy" and pane.pager:
            # 面板開著時打字、Enter 都進不了輸入框;esc 只關面板
            if key in ("Esc", "esc", "Escape"):
                pane.pager = False
            return
        if key == "Enter":
            if pane.kind == "codex" and pane.overlay >= 0:
                return
            self._submit(pane)
        elif key in ("Right",) and pane.overlay >= 0:
            pane.overlay += 1
        elif key in ("Esc", "esc", "Escape") and pane.overlay >= 0:
            pane.overlay = -1
        elif key == "ctrl+u":
            pane.draft = ""

    def handle(self, args: list[str]) -> "tuple[int, str, str]":
        if args[:1] == ["--machine"]:
            args = args[2:]
        if self.down:
            return 1, "", "error: could not connect to herdr server"

        def ok(result: dict) -> "tuple[int, str, str]":
            return 0, json.dumps({"id": "fake", "result": result}), ""

        def err(code: str) -> "tuple[int, str, str]":
            return 1, "", json.dumps({"error": {"code": code, "message": code}})

        head = tuple(args[:2])
        if self.queries_down and head not in {("pane", "send-text"), ("pane", "send-keys")}:
            return 1, "", "error: timed out waiting for herdr"
        if head == ("session", "list"):
            return 0, json.dumps({"sessions": [{"name": "default", "default": True, "socket_path": SOCKET}]}), ""
        if head == ("notification", "show"):
            return 0, "", ""
        if head == ("agent", "list"):
            return ok({"agents": [
                self._agent_record(p) for p in self.panes.values() if p.kind and p.registered
            ]})
        if head == ("pane", "list"):
            return ok({"panes": [self._pane_record(p) for p in self.panes.values()]})
        if head == ("pane", "current"):
            pane = self.panes.get(self.caller)
            return ok({"pane": self._pane_record(pane)}) if pane else err("pane_not_found")
        target = args[-1] if head != ("pane", "process-info") else args[3]
        if head in {("pane", "send-text"), ("pane", "send-keys"), ("agent", "rename"), ("pane", "rename")}:
            target = args[2]
        pane = self.panes.get(target)
        if head == ("agent", "get"):
            if pane is None or not pane.kind or not pane.registered:
                return err("agent_not_found")
            return ok({"agent": self._agent_record(pane)})
        if pane is None:
            return err("pane_not_found")
        if head == ("pane", "get"):
            return ok({"pane": self._pane_record(pane)})
        if head == ("pane", "read"):
            if "recent-unwrapped" in args:
                # 一段連續的捲動紀錄:shell 的畫面本來就是 recent 的尾巴,不要重複
                tail = f"$ {pane.draft}\n" if pane.kind is None else self.screen(pane)
                return 0, "\n".join(pane.recent) + "\n" + tail, ""
            return 0, self.screen(pane), ""
        if head == ("pane", "process-info"):
            if self.process_info_down:
                return 1, "", "error: process info unavailable"
            fg = pane.pid if pane.kind else pane.shell_pid
            procs = [{"pid": fg, "name": pane.kind or pane.shell_name}]
            return ok({"process_info": {
                "pane_id": pane.id, "shell_pid": pane.shell_pid,
                "foreground_process_group_id": fg, "foreground_processes": procs,
            }})
        if head == ("pane", "send-text"):
            text = " ".join(args[3:])
            self.typed.append((pane.id, text))
            if not (pane.kind == "agy" and pane.pager):
                pane.draft += text
            return 0, "", ""
        if head == ("pane", "send-keys"):
            for key in args[3:]:
                self._keys(pane, key)
            return 0, "", ""
        if head == ("agent", "rename"):
            pane.name = args[3]
            return ok({"agent": self._agent_record(pane)})
        if head == ("pane", "rename"):
            pane.label = args[3]
            return ok({"pane": self._pane_record(pane)})
        if head == ("pane", "close"):
            del self.panes[pane.id]
            return ok({})
        return err("unsupported")


def next_id(session: str) -> str:
    """A new conversation id of the same shape (Codex ids must stay UUIDs)."""
    try:
        return f"{session[:-4]}{(int(session[-4:], 16) + 1) % 0x10000:04x}"
    except ValueError:
        return f"{session}-new"


def default_submit(fake: FakeHerdr, pane: Pane, line: str) -> None:
    """What an Enter does by default: agents run slash commands, shells start agents."""
    if pane.kind is None:
        fresh = _FRESH.match(line)
        if fresh and fake.fresh_starts:
            kind = fresh.group("kind")
            pane.kind = kind
            pane.real = fake.fresh_session
            pane.session = pane.real if kind != "codex" else ""
            pane.pid = fake._new_pid()
            pane.status = fake.resume_status
            pane.name = ""
            pane.env = {k: v.strip("'") for k, v in _ENV.findall(line)}
            if kind == "claude" and fresh.group("rc"):
                pane.bridge = "bridge-fresh"
            return
        match = _RESUME.search(line)
        if not match:
            pane.recent.append(f"$ {line}")
            return
        kind = next(k for k in ("claude", "codex", "agy") if match.group(k))
        pane.kind = kind
        pane.real = match.group(kind)
        pane.session = pane.real if kind != "codex" else ""
        pane.pid = fake._new_pid()
        pane.cmdline = pane.real if kind == "codex" else ""
        pane.status = fake.resume_status
        pane.env = {k: v.strip("'") for k, v in _ENV.findall(line)}
        if kind == "claude" and "--rc" in line.split():
            pane.bridge = pane.bridge or "bridge-kept"
        return
    if line == "/exit" and pane.kind == "claude" and pane.background:
        # herdr 把這個確認框判成 blocked(footer 是 enter to confirm · esc to cancel)
        pane.exit_dialog = True
        pane.status = "blocked"
        return
    if line == "/exit":
        if pane.kind == "codex":
            pane.recent += ["To reconnect, run:", f"  codex resume {pane.real}"]
        elif pane.kind == "agy":
            pane.recent.append(f"agy --conversation={pane.real}")
        fake.dead.add(pane.pid)
        pane.kind = None
        pane.status = ""
        pane.session = ""
        pane.registered = True
        return
    if line == "/status" and pane.kind == "codex":
        pane.overlay = 0
        return
    if line in ("/new", "/clear"):
        pane.real = next_id(pane.real)
        if pane.kind != "codex" or pane.session:
            pane.session = pane.real
        return


def install(monkeypatch, clock: "Clock | None" = None) -> FakeHerdr:
    """Route every `herdr` subprocess to a FakeHerdr; patch the clock and pane pids."""
    from ai_config import pane_agents, processes

    clock = clock or Clock()
    fake = FakeHerdr(clock)
    real_which = shutil.which
    real_run = subprocess.run

    def which(name, *args, **kwargs):
        return BINARY if name == "herdr" else real_which(name, *args, **kwargs)

    def run(argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)) and argv and argv[0] == BINARY:
            fake.argv.append(list(argv))
            code, out, errout = fake.handle(list(argv[1:]))
            return subprocess.CompletedProcess(list(argv), code, out, errout)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", which)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(time, "sleep", clock.sleep)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setenv("HERDR_SOCKET_PATH", SOCKET)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.setattr(pane_agents, "pane_pid", fake.pane_pid)
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: True)
    monkeypatch.setattr(
        pane_agents, "codex_cmdline_session",
        lambda pid, **_kw: next(
            (p.cmdline for p in fake.panes.values() if p.pid == pid and p.kind == "codex"), "",
        ),
    )
    monkeypatch.setattr(processes, "pid_alive", fake.alive)
    monkeypatch.setattr(processes, "signal_window_change", fake.redrawn.append)
    monkeypatch.setattr(processes, "_windows_process_parents", fake.windows_parents)
    monkeypatch.setattr(
        pane_agents, "codex_env",
        lambda pid, **_kw: next(
            (dict(p.env) for p in fake.panes.values() if p.pid == pid and p.kind == "codex"), {},
        ),
    )
    monkeypatch.setattr(
        pane_agents, "claude_session_record",
        lambda pid, **_kw: next(
            ({"sessionId": p.real, "bridgeSessionId": p.bridge, "pid": pid, "name": p.name}
             for p in fake.panes.values() if p.pid == pid and p.kind == "claude"), {},
        ),
    )
    monkeypatch.setattr(
        pane_agents, "agy_presence_session",
        lambda pid, **_kw: next(
            (p.real for p in fake.panes.values() if p.pid == pid and p.kind == "agy"), "",
        ),
    )
    return fake


def route_driver_through_messaging(monkeypatch) -> None:
    """For tests written against messaging's herdr wrappers: send pane_driver's executor to them.

    A wrapper the test did not replace answers as if herdr were not installed,
    so nothing reaches a real herdr and the wrappers cannot call each other in a loop.
    """
    from ai_config import messaging, pane_driver

    originals = {name: getattr(messaging, name) for name in ("_herdr", "_herdr_run", "_herdr_text")}
    # 窗格鎖的鍵值要知道 herdr socket;給一個固定的,就不會多問一次 session list
    monkeypatch.setenv("HERDR_SOCKET_PATH", SOCKET)

    def stub(name: str):
        current = getattr(messaging, name)
        return None if current is originals[name] else current

    def run(*args: str, timeout: float = 30.0, machine: str = "", socket_path: str = ""):
        remote = {"machine": machine} if machine else {}
        head = tuple(args[:2])
        if head in {("pane", "send-text"), ("pane", "send-keys"), ("agent", "start")}:
            typed = stub("_herdr_run")
            if typed is None:
                return -1, "", "herdr not found"
            code, out = typed(*args, timeout=timeout, **remote)
            return code, out, ""
        if head == ("pane", "read"):
            read = stub("_herdr_text")
            if read is None:
                return -1, "", "herdr not found"
            out = read(*args, **remote)
            return (0, out, "") if out else (1, "", "")
        query = stub("_herdr")
        if query is None:
            return -1, "", "herdr not found"
        answer = query(*args, timeout=timeout, **remote)
        return (0, json.dumps(answer), "") if answer is not None else (-1, "", "")

    monkeypatch.setattr(pane_driver, "run", run)
