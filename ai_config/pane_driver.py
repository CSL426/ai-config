"""The one place that types into herdr panes, and the checks it makes first.

Everything that makes an agent in a herdr pane do something (acg msg,
`agents send`, handoff restart, session rename, `agents restart`,
switch-account, spawn) goes through here, so the checks cannot drift
between copies again:

- one herdr executor; an unanswered query raises `HerdrUnavailable` and is
  never read as "no agent in this pane";
- one lock per pane, keyed by (herdr socket or machine, pane id), held by
  every writer, re-entrant within a thread;
- `type_into_agent` re-checks under that lock, right before the keystrokes,
  that the agent is there, is the expected kind, is stopped (not working or
  blocked unless a message asks for it), has an empty input box and still
  holds the expected conversation; anything it cannot confirm is a refusal;
- `type_into_shell` only types once the pane's own shell is back in the
  foreground and the old agent process is gone;
- one Codex `/status` probe and one detached spawner.

herdr 0.9.5 `pane send-text` joins every argument after the pane id with
spaces and types them literally, `--` included (verified 2026-12-08), so the
text is passed as the single last argument and never preceded by `--`.
"""

import contextlib
import hashlib
import json
import ntpath
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path

from . import pane_agents, processes, transcripts
from .locking import exclusive_lock
from .subproc import UTF8, background, no_window

ENTER_DELAY = pane_agents.ENTER_DELAY
QUIET_POLLS = pane_agents.QUIET_POLLS
STOPPED = frozenset({"idle", "done"})
POLL_SECONDS = 1.0
LOCK_WAIT = 5.0
EXIT_TIMEOUT = 60.0
# agy 打了 /exit 之後，先等這麼久看它有沒有被面板吃掉
AGY_PANEL_WAIT = 10.0
EXIT_HINT_WAIT = 10.0
STATUS_DELAY = 1.0
STATUS_KEY_DELAY = 0.3
STATUS_LIMIT = 10.0
STATUS_SCROLLS = 8
# 背景動作(清空接手、改名、自我重開)一格一次;記號比最長的等待還舊就是上一個沒收尾就死了
SCHEDULE_STALE = 2400.0

# /status 卡片的開頭:標題或分頁列(窄窗格只剩「‹ Configuration Session」)
_STATUS_CARD = re.compile(
    r"Session status|Overview\s+Configuration|Configuration\s+Session", re.IGNORECASE,
)
_STATUS_NAV = re.compile(r"←/?→", re.IGNORECASE)
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_EXIT_HINT = re.compile(
    rf"^\s*(?:To (?:continue this session|reconnect), run\s*:?\s*)?codex resume ({_UUID})\s*$",
    re.IGNORECASE | re.MULTILINE,
)
# Claude 還有背景工作(背景 shell、子代理、workflow)時,/exit 不會離開,而是停在這個確認框:
# 「Background work is running / The following will stop when you exit: / 1. Exit and stop tasks /
# 2. Move to background and exit / 3. Stay / enter to confirm · esc to cancel」(2.1.353 實測,
# 一個背景 shell 就會跳)。三個字串都要在畫面底部才算,免得對話裡引用的文字被當成確認框
_BACKGROUND_DIALOG = ("background work is running", "exit and stop tasks", "esc to cancel")
_BACKGROUND_DIALOG_LINES = 20
# Claude 底部狀態列上的「· 1 shell · ↓ to manage」;混著子代理時寫成「· 2 background tasks ·」(2.1.357 實測)
_BACKGROUND_COUNT = re.compile(
    r"(?:^|·)\s*[1-9]\d*\s+(?:(?:background\s+)?shells?|background\s+tasks?)\s*(?:·|$)", re.IGNORECASE,
)
_BOX_RULE = re.compile(r"^\s*─{10,}\s*$")
# 送訊息時,忙碌中的 agent 可能正在重畫,畫面上暫時沒有輸入框(2026-12-23,Windows)
BOX_WAIT = 15.0
# 按 Esc 之後等確認框收起來的時間
BACKGROUND_DIALOG_CLOSE = 10.0
_CODEX_NEW_PROMPT = "where should the new conversation run?"
_CODEX_NEW_CURRENT_WORKTREE = re.compile(r"›\s*1\.\s*use\s+current\s+git\s+worktree\b", re.IGNORECASE)


class PaneError(Exception):
    """A pane action was refused or could not be confirmed."""


class HerdrUnavailable(PaneError):
    """herdr did not answer, so nothing about the pane is known."""


class PaneBusy(PaneError):
    """Another acg is already typing into the pane."""


class ExitNotConfirmed(PaneError):
    """The exit command was typed but the agent was not seen to leave."""


class PaneNotReady(PaneError):
    """The pane is not ready for this keystroke yet (busy, draft or menu, card not open).

    Flows that wait for a state change may retry it until their deadline;
    anything else that is refused is a plain PaneError and ends the flow.
    """


class BoxNotShown(PaneNotReady):
    """No input box on the screen right now; nothing was typed."""


class BackgroundWorkRunning(PaneNotReady):
    """Claude kept running after /exit because it still has background work.

    Claude asked whether to stop that work; the question was cancelled with
    Esc, so the agent, its conversation and its background work are as they
    were. Try again once the work has finished; never answer the question.
    """


# ─── the herdr executor ───────────────────────────────────────


_hook: ContextVar[tuple[str, float] | None] = ContextVar("herdr_hook", default=None)


@contextlib.contextmanager
def hook_session(binary: str) -> Iterator[None]:
    """Keep nested pane and socket lookups on the same binary and hook deadline."""
    # Leave two seconds of the ten-second hook for process startup and cleanup.
    token = _hook.set((binary, time.monotonic() + 8))
    try:
        yield
    finally:
        _hook.reset(token)


def run(
    *args: str, timeout: float = 30.0, machine: str = "", socket_path: str = "",
) -> "tuple[int, str, str]":
    """Run one herdr command: (exit code, stdout, stderr); code -1 when it never answered."""
    hook = _hook.get()
    binary = hook[0] if hook else shutil.which("herdr")
    if hook:
        timeout = min(timeout, 5.0, hook[1] - time.monotonic())
        if timeout <= 0:
            return -1, "", "hook deadline exceeded"
    if binary is None:
        return -1, "", "herdr not found"
    target = ["--machine", machine] if machine else []
    env = {**os.environ, "HERDR_SOCKET_PATH": socket_path} if socket_path else None
    try:
        done = subprocess.run(
            [binary, *target, *args], capture_output=True, text=True, **UTF8,
            # 遠端機器走 SSH:要問密碼或主機金鑰時不能卡在終端機上
            stdin=subprocess.DEVNULL, env=env, timeout=timeout, check=False,
            creationflags=no_window(),
        )
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)
    return done.returncode, done.stdout or "", done.stderr or ""


def _json(*texts: str) -> "dict | None":
    for text in texts:
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def call(
    *args: str, timeout: float = 10.0, machine: str = "", socket_path: str = "",
) -> "dict | None":
    """herdr's JSON answer (result or error); None when herdr is missing or did not answer."""
    _code, out, err = run(*args, timeout=timeout, machine=machine, socket_path=socket_path)
    if _hook.get() and _code != 0:
        # Preserve structured errors such as agent_not_found, never a failed result.
        for stream in (out, err):
            error = (_json(stream) or {}).get("error")
            if isinstance(error, dict):
                return {"error": error}
        return None
    return _json(out, err)


def error_text(output: str) -> str:
    value = _json(output)
    if value is not None and isinstance(value.get("error"), dict):
        err = value["error"]
        return str(err.get("message") or err.get("code") or output[:200])
    return output.strip()[:200]


def result(*args: str, timeout: float = 10.0, machine: str = "") -> dict:
    """The `result` object of a herdr call; raises when herdr refused or did not answer."""
    answer = call(*args, timeout=timeout, machine=machine)
    if answer is None:
        raise HerdrUnavailable(f"herdr 沒有回應(herdr {' '.join(args[:2])})")
    got = answer.get("result")
    if isinstance(got, dict):
        return got
    error = answer.get("error")
    reason = error.get("message") or error.get("code") if isinstance(error, dict) else ""
    raise PaneError(f"herdr {' '.join(args[:2])}:{reason or '回應格式不對'}")


def text(*args: str, machine: str = "") -> str:
    """Plain output of a herdr command (pane read); '' when it failed."""
    code, out, _err = run(*args, machine=machine)
    return out if code == 0 else ""


def socket() -> str:
    """The socket of the herdr session herdr's own CLI talks to.

    HERDR_SOCKET_PATH wins over HERDR_SESSION, which wins over the default
    session (checked against herdr 0.9.3). Empty when it cannot be told.
    """
    explicit = os.environ.get("HERDR_SOCKET_PATH", "").strip()
    if explicit:
        return explicit
    wanted = os.environ.get("HERDR_SESSION", "").strip()
    listed = call("session", "list", "--json", timeout=5.0)
    sessions = (listed or {}).get("sessions")
    for session in sessions if isinstance(sessions, list) else []:
        if not isinstance(session, dict):
            continue
        if (session.get("name") == wanted) if wanted else session.get("default"):
            return str(session.get("socket_path") or "")
    return ""


# ─── strict pane queries ──────────────────────────────────────


def agent(pane: str, *, machine: str = "") -> "dict | None":
    """herdr's agent record for the pane; None only when herdr says there is no agent."""
    answer = call("agent", "get", pane, timeout=10.0, machine=machine)
    if answer is None:
        raise HerdrUnavailable(f"herdr 沒有回應,不知道窗格 {pane} 裡有沒有 agent")
    got = (answer.get("result") or {}).get("agent") if isinstance(answer.get("result"), dict) else None
    if isinstance(got, dict):
        return got
    error = answer.get("error")
    if isinstance(error, dict) and error.get("code") == "agent_not_found":
        return None
    raise HerdrUnavailable(f"herdr 讀不到窗格 {pane} 的 agent:{error_text(json.dumps(answer))}")


def pane_info(pane: str, *, machine: str = "") -> dict:
    record = result("pane", "get", pane, machine=machine).get("pane")
    if not isinstance(record, dict):
        raise PaneError(f"herdr 回應缺少窗格 {pane} 的資料")
    return record


def process_info(pane: str) -> dict:
    info = result("pane", "process-info", "--pane", pane).get("process_info")
    if not isinstance(info, dict):
        raise PaneError(f"herdr 回應缺少窗格 {pane} 的行程資料")
    return info


def screen(pane: str, *, machine: str = "", recent: bool = False, ansi: bool = True) -> str:
    """What the pane shows; raises when herdr cannot read it (an unread box is not an empty box)."""
    code, out, err = run(
        "pane", "read", "--source", "recent-unwrapped" if recent else "visible",
        "--format", "ansi" if ansi else "text", pane, machine=machine,
    )
    if code != 0:
        raise HerdrUnavailable(f"讀不到窗格 {pane} 的畫面:{error_text(err or out) or code}")
    return out


def foreground(pane: str, pid: int) -> bool:
    procs = process_info(pane).get("foreground_processes")
    return isinstance(procs, list) and any(
        isinstance(row, dict) and row.get("pid") == pid for row in procs
    )


def git_bash_pane(pane: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        pid = process_info(pane).get("shell_pid")
    except PaneError:
        return False
    if not isinstance(pid, int):
        return False
    executable = ntpath.normcase(ntpath.normpath(processes.executable_path(pid))).replace("\\", "/")
    return executable.endswith(("/git/bin/bash.exe", "/git/usr/bin/bash.exe"))


def shell_ready(pane: str, old_pid: "int | None" = None) -> bool:
    """The pane's own shell holds the foreground and the old agent process is gone.

    Anything herdr cannot tell (no shell pid, no process list) counts as not ready.
    """
    try:
        info = process_info(pane)
    except PaneError:
        return False
    shell = info.get("shell_pid")
    procs = info.get("foreground_processes")
    if not shell or shell != info.get("foreground_process_group_id") or not isinstance(procs, list):
        return False
    # Windows herdr can report the shell when its process selector finds no agent,
    # even if the shell still has a different program running under it.
    if not processes.shell_has_no_windows_children(shell):
        return False
    if old_pid is None:
        return True
    if any(isinstance(row, dict) and row.get("pid") == old_pid for row in procs):
        return False
    return not processes.pid_alive(old_pid)


# ─── one lock per pane ────────────────────────────────────────

_held = threading.local()


def _where(machine: str) -> str:
    """Which herdr server a pane id belongs to; pane ids repeat in every server."""
    if machine:
        return f"machine:{machine}"
    sock = socket()
    if not sock:
        # 猜一個鍵值會讓兩個 acg 鎖到不同檔案:不知道是哪個 herdr 就不動窗格
        raise HerdrUnavailable("讀不到 herdr 的 socket,無法鎖住窗格;沒有動它")
    return os.path.normcase(os.path.abspath(sock))


def _digest(where: str, pane: str) -> str:
    return hashlib.sha256(f"{where}\0{pane}".encode()).hexdigest()[:32]


@contextlib.contextmanager
def pane_lock(pane: str, *, machine: str = "", wait: float = LOCK_WAIT) -> Iterator[None]:
    """Hold the pane's lock; re-entrant in one thread, refused after `wait` seconds otherwise."""
    key = (machine, pane)
    held: dict = _held.__dict__.setdefault("names", {})
    if held.get(key):
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    name = f"pane-{_digest(_where(machine), pane)}.lock"
    deadline = time.monotonic() + wait
    while True:
        with exclusive_lock(name) as acquired:
            if acquired:
                held[key] = 1
                try:
                    yield
                finally:
                    held.pop(key, None)
                return
        if time.monotonic() >= deadline:
            raise PaneBusy(f"窗格 {pane} 正在由另一個 acg 操作;沒有動它")
        time.sleep(0.2)


# ─── identity ─────────────────────────────────────────────────


def _kind(kind: "pane_agents.Kind | str") -> str:
    return kind.name if isinstance(kind, pane_agents.Kind) else str(kind)


def current_session(pane: str, record: dict, kind: pane_agents.Kind, pid: "int | None") -> str:
    """The conversation a Claude or agy pane holds, without typing; '' when unknown.

    Codex is never answered here: herdr's value for Codex can belong to another
    pane, so only `codex_status_session` (typed) identifies a Codex thread.
    """
    if kind == pane_agents.CODEX:
        return ""
    if kind == pane_agents.CLAUDE and not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
        value = pane_agents.claude_session_record(pid).get("sessionId")
        if isinstance(value, str) and value.strip():
            value = value.strip()
            if not transcripts.continued_elsewhere(value):
                return value
            # 對話轉成背景 session 後,窗格的行程只負責顯示,它的紀錄停在轉走前的 id
            # (2026-12-22)。改看 herdr,但它可能過期:背景 session 自己的紀錄也要是同一段才算
            live = pane_agents.herdr_session_id(record)
            if live.lower() == value.lower() or not pane_agents.is_background_session(live):
                return ""
            return live
    return pane_agents.session_id(record, pid)


def _same(left: str, right: str, kind: str) -> bool:
    if kind == pane_agents.CODEX.name:
        return left.lower() == right.lower()
    return left == right


def _check_agent(
    pane: str, kind: str, session: str, pid: "int | None", allow_working: bool, machine: str,
) -> str:
    """The agent's status once everything about it was as expected."""
    record = agent(pane, machine=machine)
    if record is None:
        raise PaneError(f"窗格 {pane} 裡沒有 agent(可能已回到 shell);沒有打字")
    if record.get("agent") != kind:
        raise PaneError(f"窗格 {pane} 現在不是 {kind}(目前為 {record.get('agent') or '未知'});沒有打字")
    status = str(record.get("agent_status") or "")
    if status == "blocked":
        raise PaneError(f"窗格 {pane} 停在確認或問題畫面,先在 herdr 裡處理;沒有打字")
    if status == "working" and not allow_working:
        raise PaneNotReady(f"窗格 {pane} 正在忙(working);沒有打字")
    if status not in STOPPED and status != "working":
        raise PaneError(f"窗格 {pane} 的狀態是 {status or '未知'};沒有打字")
    resolved = pane_agents.get_kind(kind)
    if pid is not None and (resolved is None or pane_agents.pane_pid(pane, resolved) != pid):
        raise PaneError(f"窗格 {pane} 裡已經換了一個行程;沒有打字")
    if not session:
        return status
    if resolved is None:
        raise PaneError(f"不認得 {kind},無法確認窗格 {pane} 的對話;沒有打字")
    if resolved == pane_agents.CODEX:
        # Codex 的對話只能靠 /status 確認:呼叫端探測過,這裡守住是同一個行程
        if pid is None:
            raise PaneError(f"沒有行程可以比對,無法確認窗格 {pane} 的 Codex 對話;沒有打字")
        return status
    now = current_session(pane, record, resolved, pid)
    if not now or not _same(now, session, kind):
        raise PaneError(f"窗格 {pane} 裡已經不是預期的那段對話;沒有打字")
    return status


# agy 的可捲動面板(額度、用量):開著時打字與 Enter 都進不了輸入框，底部寫著 esc Close
_AGY_PANEL = "esc Close"


def _panel_in(text: str) -> bool:
    return any(_AGY_PANEL in line for line in text.splitlines()[-6:])


def _agy_panel_open(pane: str, machine: str = "") -> bool:
    return _panel_in(screen(pane, machine=machine))


def read_box(
    pane: str, kind: str, machine: str = "", shown: str = "", *, redraw: bool = True,
) -> "tuple[str, str]":
    """(state, draft): the input box as 'empty', 'draft', 'no_prompt', or 'unreadable'.

    An idle agy prints its own log lines over its input box, which read as a
    draft or hide the box, so agy is redrawn once before either counts.
    `redraw=False` only looks: a dry run, or an agent that is not idle.
    """
    from . import messaging

    shown = shown or screen(pane, machine=machine)
    if not shown.strip():
        return "unreadable", ""
    state = messaging._input_state(shown, kind)
    if redraw and kind == "agy" and state != "empty" and not _panel_in(shown):
        _redraw_agy(pane, machine)
        time.sleep(STATUS_DELAY)
        shown = screen(pane, machine=machine)
        state = messaging._input_state(shown, kind)
    return state, messaging.draft_text(shown, kind) if state == "draft" else ""


def _redraw_agy(pane: str, machine: str) -> None:
    """Make agy paint its screen again; a real draft stays (checked 2026-12-22, agy 1.6.2).

    On Linux only a window-change signal does it and Ctrl+L does nothing; on
    Windows Ctrl+L does. Another machine can only be reached with keys.
    """
    if sys.platform == "win32" or machine:
        with pane_lock(pane, machine=machine):
            press(pane, "ctrl+l", machine=machine)
        return
    pid = pane_agents.pane_pid(pane, pane_agents.AGY)
    if pid is not None:
        processes.signal_window_change(pid)


def box_problem(state: str, draft: str) -> str:
    """Why an input box cannot be typed into, for people; '' when it is empty."""
    if state == "empty":
        return ""
    if state == "draft":
        return f"輸入框有草稿「{draft}」" if draft else "輸入框有草稿"
    if state == "unreadable":
        return "讀不到窗格畫面，無法確認輸入框空白"
    return "找不到輸入框（可能在選單或確認畫面）"


def _check_box(pane: str, kind: str, machine: str, *, idle: bool = True) -> None:
    shown = screen(pane, machine=machine)
    if kind == "agy" and _panel_in(shown):
        # 關 agy 的面板只按一次 Escape,而且只在真的看到面板時:沒有面板時 agy 的 Escape
        # 會預備「再按一次倒回對話」,第二下就把對話倒回去了
        press(pane, "Escape", machine=machine)
        time.sleep(STATUS_DELAY)
        shown = ""
    state, draft = read_box(pane, kind, machine, shown, redraw=idle)
    if state == "draft":
        seen = f"「{draft}」" if draft else ""
        raise PaneNotReady(f"窗格 {pane} 的輸入框裡有還沒送出的草稿{seen};沒有打字,免得黏在草稿後面")
    if state != "empty":
        raise BoxNotShown(f"在窗格 {pane} 的畫面找不到輸入框(可能在選單或確認畫面);沒有打字")


def _send(pane: str, line: str, machine: str) -> None:
    where = f"{machine} 的 herdr(或連過去的 SSH)" if machine else "herdr"
    code, out, err = run("pane", "send-text", pane, line, timeout=30.0, machine=machine)
    if code < 0:
        raise HerdrUnavailable(f"{where} 沒有回應;文字可能已經送到,重送前先看畫面")
    if code != 0:
        raise PaneError(f"herdr:{error_text(err or out) or f'send-text exit {code}'}")
    # agy 打字時會跳出斜線選單,太快按 Enter 會被吃掉(實測 0.5 秒不夠,要 1.2 秒)
    time.sleep(ENTER_DELAY)
    press(pane, "Enter", machine=machine)


def press(pane: str, *keys: str, machine: str = "") -> None:
    """Raw key presses. Callers check the pane themselves; prefer the typed helpers."""
    where = f"{machine} 的 herdr(或連過去的 SSH)" if machine else "herdr"
    code, out, err = run("pane", "send-keys", pane, *keys, timeout=30.0, machine=machine)
    if code < 0:
        raise HerdrUnavailable(f"{where} 沒有回應;按鍵可能已經送到,重送前先看畫面")
    if code != 0:
        raise PaneError(f"herdr:{error_text(err or out) or f'send-keys exit {code}'}")


def type_into_agent(
    pane: str,
    kind: "pane_agents.Kind | str",
    session: str,
    line: str,
    *,
    pid: "int | None" = None,
    allow_working: bool = False,
    machine: str = "",
) -> None:
    """Type one line into an agent's input box and press Enter, after every check.

    `session` pins the conversation ('' = the caller does not pin one, as a
    message does); `pid` pins the process (required to pin a Codex thread).
    `allow_working` is only for messages, which an agent queues while busy.
    A busy agent redraws, so its box can be missing for a moment: a message
    waits a little for it, with every check made again before typing.
    """
    name = _kind(kind)
    with pane_lock(pane, machine=machine):
        deadline = time.monotonic() + (BOX_WAIT if allow_working else 0.0)
        while True:
            status = _check_agent(pane, name, session, pid, allow_working, machine)
            try:
                _check_box(pane, name, machine, idle=status in STOPPED)
                break
            except BoxNotShown:
                if time.monotonic() >= deadline:
                    raise
            time.sleep(POLL_SECONDS)
        _send(pane, line, machine)


def type_into_shell(
    pane: str, line: str, old_pid: "int | None", *, terminal: str = "",
) -> None:
    """Type a command at the pane's shell prompt; refused unless the shell is surely back."""
    with pane_lock(pane):
        if terminal and pane_info(pane).get("terminal_id") != terminal:
            raise PaneError(f"窗格 {pane} 的終端已經換了;沒有打字")
        if agent(pane) is not None:
            raise PaneError(f"窗格 {pane} 裡還有 agent;沒有在它的輸入框打 shell 指令")
        if not shell_ready(pane, old_pid):
            raise PaneError(f"窗格 {pane} 的 shell 還沒回到前景(或確認不了);沒有打字")
        _send(pane, line, "")


# ─── waiting ──────────────────────────────────────────────────


def wait_for_shell(pane: str, old_pid: "int | None", timeout: float = EXIT_TIMEOUT) -> bool:
    """Until herdr says the agent is gone and the shell is back; herdr outages keep waiting."""
    deadline = time.monotonic() + timeout
    while True:
        with contextlib.suppress(HerdrUnavailable):
            if agent(pane) is None and shell_ready(pane, old_pid):
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def wait_settled(
    pane: str, kind: "pane_agents.Kind | str", timeout: float,
) -> "tuple[dict | None, str]":
    """The `kind` agent once it reads stopped QUIET_POLLS times in a row; (None, reason) otherwise."""
    name = _kind(kind)
    deadline = time.monotonic() + timeout
    quiet = 0
    while True:
        try:
            record = agent(pane)
        except HerdrUnavailable:
            record = None
        if record and record.get("agent") == name:
            status = str(record.get("agent_status") or "")
            if status == "blocked":
                return None, "停在確認或問題畫面(blocked)"
            quiet = quiet + 1 if status in STOPPED else 0
            if quiet >= QUIET_POLLS:
                return record, ""
        else:
            quiet = 0
        if time.monotonic() >= deadline:
            return None, f"{int(timeout)} 秒內沒有停在閒置"
        time.sleep(POLL_SECONDS)


# ─── Codex ────────────────────────────────────────────────────


def exit_hints(pane: str) -> list[str]:
    """`codex resume <id>` lines a Codex printed on exit, oldest first."""
    try:
        shown = screen(pane, recent=True, ansi=False)
    except PaneError:
        return []
    return [match.lower() for match in _EXIT_HINT.findall(shown)]


def _status_card(shown: str, seen: bool) -> "str | None":
    """The /status card's text, without the transcript above it; None when it is not open.

    Once the card has been seen, a screen that only shows its key hint is the
    card scrolled to its end (the heading scrolled away in a short pane).
    """
    from . import messaging

    plain = messaging._strip_ansi(shown)
    starts = list(_STATUS_CARD.finditer(plain))
    if starts:
        return plain[starts[-1].start():]
    if seen and _STATUS_NAV.search(plain):
        return plain
    return None


def codex_status_session(pane: str, pid: int) -> str:
    """Open Codex `/status`, move to its Session tab, read the thread id, close it.

    The id is read only from the card itself, never from the transcript above
    it. No key is sent unless the card is open, and each key only while the
    same terminal shows the same Codex process in the foreground. Narrow panes
    wrap the id over several lines and short ones scroll the card (`↓`).
    """
    with pane_lock(pane):
        terminal = pane_info(pane).get("terminal_id")

        def key(name: str) -> None:
            if pane_info(pane).get("terminal_id") != terminal or not foreground(pane, pid):
                raise PaneError(f"窗格 {pane} 的 Codex 已經換了;停止操作 /status")
            press(pane, name)

        def read() -> "str | None":
            return _status_card(screen(pane), seen=True)

        type_into_agent(pane, pane_agents.CODEX, "", "/status", pid=pid)
        card = None
        try:
            deadline = time.monotonic() + STATUS_LIMIT
            while card is None and time.monotonic() < deadline:
                time.sleep(STATUS_DELAY)
                card = _status_card(screen(pane), seen=False)
            if card is None:
                raise PaneNotReady(f"窗格 {pane} 打了 /status 但卡片沒有打開;沒有按任何鍵")
            found = pane_agents.parse_codex_status_session(card)
            for _ in range(2):
                if found:
                    break
                key("Right")
                time.sleep(STATUS_KEY_DELAY)
                card = read()
                if card is None:
                    raise PaneNotReady(f"窗格 {pane} 的 /status 卡片不見了")
                found = pane_agents.parse_codex_status_session(card)
            scrolls = 0
            while not found and "↓" in card and scrolls < STATUS_SCROLLS:
                key("Down")
                scrolls += 1
                time.sleep(STATUS_KEY_DELAY)
                card = read()
                if card is None:
                    raise PaneNotReady(f"窗格 {pane} 的 /status 卡片不見了")
                found = pane_agents.parse_codex_status_session(card)
        finally:
            # 只在卡片真的開著時按 Esc:沒開就不送任何鍵
            with contextlib.suppress(PaneError):
                if _status_card(screen(pane), seen=card is not None) is not None:
                    key("Esc")
                    time.sleep(STATUS_KEY_DELAY)
        if not found:
            raise PaneNotReady(f"窗格 {pane} 的 /status 畫面讀不到 Codex 的 session id")
        return found.lower()


def confirm_codex_new_picker(pane: str, pid: int) -> bool:
    """Accept Codex 0.174+'s `/new` worktree picker on option 1 (current worktree)."""
    from . import messaging

    with pane_lock(pane):
        # 窄窗格會把題目折成兩行(實測):比對前把空白併起來
        plain = " ".join(messaging._strip_ansi(screen(pane)).split())
        if _CODEX_NEW_PROMPT not in plain.lower():
            return False
        if not _CODEX_NEW_CURRENT_WORKTREE.search(plain):
            raise PaneError(f"窗格 {pane} 的 Codex /new 工作區選單沒停在目前 worktree;沒有自動確認")
        if not foreground(pane, pid):
            raise PaneError(f"窗格 {pane} 的 Codex 已經換了;沒有確認 /new")
        press(pane, "Enter")
        time.sleep(STATUS_DELAY)
        return True


def exit_agent(
    pane: str,
    kind: pane_agents.Kind,
    session: str,
    pid: int,
    *,
    timeout: float = EXIT_TIMEOUT,
) -> str:
    """Type the exit command after every check and wait for the shell to return.

    Returns the thread id Codex printed on exit ('' for other kinds, or when
    none appeared); raises when the agent did not leave. A Claude that shows
    running background work is not asked at all: the question it would open
    in front of the user only ever gets cancelled.
    """
    with pane_lock(pane):
        if kind == pane_agents.CLAUDE and background_work_shown(pane):
            raise BackgroundWorkRunning(f"窗格 {pane} 的 Claude 還有背景工作在跑;沒有打 /exit,背景工作照常")
        before = exit_hints(pane) if kind == pane_agents.CODEX else []
        type_into_agent(pane, kind, session, kind.exit_command, pid=pid)
        # 額度用完時 agy 會自己跳出面板，剛打的 /exit 被吃掉(2026-12-14):關掉面板再打一次
        if (
            kind == pane_agents.AGY and not wait_for_shell(pane, pid, AGY_PANEL_WAIT)
            and agent(pane) is not None and _agy_panel_open(pane)
        ):
            type_into_agent(pane, kind, session, kind.exit_command, pid=pid)
        if kind == pane_agents.CLAUDE:
            _wait_claude_exit(pane, pid, timeout)
        elif not wait_for_shell(pane, pid, timeout):
            raise ExitNotConfirmed(
                f"窗格 {pane} 打了 {kind.exit_command} 後 {int(timeout)} 秒內沒有確認回到 shell"
            )
        if kind != pane_agents.CODEX:
            return ""
        deadline = time.monotonic() + EXIT_HINT_WAIT
        while True:
            printed = _new_hint(before, exit_hints(pane))
            if printed:
                return printed
            if time.monotonic() >= deadline:
                return ""
            time.sleep(POLL_SECONDS)


def background_exit_dialog(shown: str) -> bool:
    """Whether the bottom of a Claude screen is the 'Background work is running' question."""
    from . import messaging

    lines = [line for line in messaging._strip_ansi(shown).splitlines() if line.strip()]
    bottom = " ".join(" ".join(lines[-_BACKGROUND_DIALOG_LINES:]).split()).lower()
    return all(marker in bottom for marker in _BACKGROUND_DIALOG)


def background_work_shown(pane: str) -> bool:
    """Claude's status line still counts background work ('· 1 shell', '· 2 background tasks').

    Everything under the input box is read, not a fixed number of lines: the
    list of running subagents sits below the status line and pushes it up.
    """
    from . import messaging

    try:
        shown = screen(pane)
    except PaneError:
        return False
    lines = [line for line in messaging._strip_ansi(shown).splitlines() if line.strip()]
    rules = [index for index, line in enumerate(lines) if _BOX_RULE.match(line)]
    footer = lines[rules[-1] + 1:] if rules else lines[-3:]
    return any(_BACKGROUND_COUNT.search(line) for line in footer)


def _wait_claude_exit(pane: str, pid: int, timeout: float) -> None:
    """Until Claude's shell is back; cancel the background-work question if Claude asks it.

    That question is never answered: "Exit and stop tasks" kills the user's
    work, and "Move to background and exit" keeps the conversation open in a
    background session, so resuming it in the pane would collide with it.
    """
    deadline = time.monotonic() + timeout
    while True:
        asking = False
        with contextlib.suppress(HerdrUnavailable):
            if agent(pane) is None and shell_ready(pane, pid):
                return
            asking = background_exit_dialog(screen(pane)) and _still_foreground(pane, pid)
        if asking:
            _cancel_background_dialog(pane, pid)
        if time.monotonic() >= deadline:
            raise ExitNotConfirmed(
                f"窗格 {pane} 打了 /exit 後 {int(timeout)} 秒內沒有確認回到 shell"
            )
        time.sleep(POLL_SECONDS)


def _still_foreground(pane: str, pid: int) -> bool:
    try:
        return foreground(pane, pid)
    except PaneError:
        return False


def _cancel_background_dialog(pane: str, pid: int) -> None:
    """Press Esc once on the question and confirm it closed; always raises."""
    press(pane, "Escape")
    deadline = time.monotonic() + BACKGROUND_DIALOG_CLOSE
    while True:
        time.sleep(POLL_SECONDS)
        closed = False
        with contextlib.suppress(HerdrUnavailable):
            closed = not background_exit_dialog(screen(pane))
        if closed and _still_foreground(pane, pid):
            raise BackgroundWorkRunning(
                f"窗格 {pane} 的 Claude 還有背景工作在跑,/exit 跳出「Background work is running」;"
                "已按 Esc 取消,沒有離開,背景工作照常"
            )
        if time.monotonic() >= deadline:
            raise ExitNotConfirmed(
                f"窗格 {pane} 的 Claude 停在「Background work is running」確認框,按了 Esc 沒有關掉;"
                "請到窗格選 Stay 或等背景工作做完"
            )


def _new_hint(before: list[str], hints: list[str]) -> str:
    """The id of a hint printed after `before` was read; '' when there is none yet.

    The read window is bounded: older hints scroll off its top, so a list that
    is the tail of `before` is the same hints, not a new one.
    """
    if not hints:
        return ""
    if len(hints) <= len(before) and before[len(before) - len(hints):] == hints:
        return ""
    return hints[-1]


# ─── which pane is mine ───────────────────────────────────────


def self_pane() -> str:
    """The herdr pane this acg runs in; '' when it cannot be told.

    Codex 0.174+ runs tool commands under one shared app-server daemon, which
    keeps HERDR_PANE_ID from whichever pane started it first (verified
    2026-12-08), so a Codex caller is found by its CODEX_THREAD_ID instead.
    """
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    thread = pane_agents.codex_env_session()
    if thread:
        return pane_agents.resolve_codex_pane(thread, fallback_pane=pane)
    return pane


# ─── background jobs ──────────────────────────────────────────


def pane_key(pane: str) -> str:
    """A file-name-safe key for this pane under this herdr: each herdr has its own w1:p1."""
    return f"{re.sub(r'[^A-Za-z0-9]', '_', pane)}-{_digest(_where(''), pane)[:12]}"


def _schedule_path(pane: str) -> Path:
    from .autoupdate import state_dir

    return state_dir() / f"pane-scheduled-{pane_key(pane)}.lock"


def claim_schedule(pane: str) -> None:
    """One background job per pane at a time: a second /clear would wipe the first one's pickup."""
    path = _schedule_path(pane)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        if time.time() - path.stat().st_mtime > SCHEDULE_STALE:
            path.unlink(missing_ok=True)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError as exc:
        raise PaneError(f"窗格 {pane} 已經排了一次背景動作(清空接手、改名或重開),還沒做完") from exc


def renew_schedule(pane: str) -> None:
    """Keep this pane's claim fresh while its background job is still waiting."""
    with contextlib.suppress(OSError, PaneError):
        os.utime(_schedule_path(pane))


def release_schedule(pane: str) -> None:
    with contextlib.suppress(OSError, PaneError):
        _schedule_path(pane).unlink(missing_ok=True)


def spawn_detached(args: list[str], pane: str) -> str:
    """Start acg's hidden command `args` detached; frees the pane's claim if it cannot start."""
    environment = dict(os.environ)
    if getattr(sys, "frozen", False):
        command, cwd = [sys.executable, *args], os.path.expanduser("~")
        # 單檔版:父行程結束會刪掉解壓目錄,子行程要自己解一份
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    else:
        # 從原始碼跑時:在這份套件的上一層執行,`-m ai_config` 才會是同一份
        command = [sys.executable, "-m", "ai_config", *args]
        cwd = str(Path(__file__).resolve().parent.parent)
    kwargs: dict = {
        "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL, "cwd": cwd, "env": environment, **background(),
    }
    try:
        subprocess.Popen(command, **kwargs)
    except OSError as exc:
        release_schedule(pane)
        raise PaneError(f"沒辦法啟動背景程序:{exc}") from exc
    return pane


def notify(message: str) -> None:
    """herdr's notification, when this herdr has it; never fails the caller."""
    code, out, err = run("notification", "show", "acg", "--body", message, timeout=10.0)
    if code != 0:
        from .shared_hooks import _log

        _log("herdr-notification", f"通知沒有送出:{error_text(err or out) or code}")
