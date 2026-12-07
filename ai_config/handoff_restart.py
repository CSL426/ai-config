"""After a handoff in a herdr pane: clear the conversation and pick the thread up again.

The user's cycle is handoff, /clear, /acg:pickup. A Claude session cannot
type its own slash commands, but herdr can type into its pane once the turn
that wrote the handoff is over. A detached process waits for that, checks
the input box is empty (text typed after a draft would be sent as part of
it, and /clear would not run), then types the two commands.
"""

import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

COMMAND = "__handoff-restart"
CLEAR = "/clear"
PICKUP = "/acg:pickup"
POLL_SECONDS = 2.0
# 狀態要連續幾次都是停著才算這一輪真的結束:回報 idle 之後還可能接著跑下一步
QUIET_POLLS = 2
TURN_LIMIT = 1800.0
STEP_LIMIT = 120.0
_STOPPED = {"idle", "done"}
_RULE = re.compile(r"^[─━═]{10,}")


class RestartError(Exception):
    pass


def _agent(pane: str) -> dict:
    from .messaging import _herdr

    got = _herdr("agent", "get", pane, timeout=10.0)
    agent = (got or {}).get("result", {}).get("agent")
    return agent if isinstance(agent, dict) else {}


def _session(agent: dict) -> str:
    session = agent.get("agent_session")
    return str(session.get("value", "")) if isinstance(session, dict) else ""


def pickup_command(thread: str = "") -> str:
    """What to type once the conversation is cleared.

    Without a thread, pickup claims every thread this session's name left,
    which survives /clear. A session with no name has to say which thread.
    """
    return f"{PICKUP} {shlex.quote(thread)}" if thread else PICKUP


def schedule(thread: str = "") -> str:
    """Start the detached half for this session's herdr pane; returns the pane."""
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    if not pane or not os.environ.get("HERDR_SOCKET_PATH", "").strip():
        raise RestartError("這個 session 不在 herdr 窗格裡;請自己 /clear,再 /acg pickup")
    agent = _agent(pane)
    if agent.get("agent") != "claude":
        raise RestartError(f"herdr 窗格 {pane} 裡不是 Claude Code;只有 Claude 能這樣清空接手")
    session = _session(agent)
    if not session:
        raise RestartError(f"herdr 讀不到窗格 {pane} 的 Claude session;請自己 /clear")
    _require_pending(thread)
    pickup = pickup_command(thread)
    environment = dict(os.environ)
    # 清空前要確認窗格裡還是寫交接的這段對話:等的時候使用者可能 /exit 又 resume 了別段
    args = [COMMAND, pane, session, pickup]
    if getattr(sys, "frozen", False):
        command, cwd = [sys.executable, *args], os.path.expanduser("~")
        # 單檔版:父行程結束會刪掉解壓目錄,子行程要自己解一份
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    else:
        # 從原始碼跑時:在這份套件的上一層執行,`-m ai_config` 才會是同一份,不是使用者站著的那個 repo
        command = [sys.executable, "-m", "ai_config", *args]
        cwd = str(Path(__file__).resolve().parent.parent)
    kwargs: dict = {
        "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL, "cwd": cwd, "env": environment,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(command, **kwargs)
    return pane


def _require_pending(thread: str) -> None:
    """Refuse to clear when there is nothing waiting to be picked up."""
    from . import handoff as hand

    if not thread:
        if not hand.own_threads():
            raise RestartError("這個 session 沒有待接的交接;先寫交接再清空")
        return
    try:
        note = hand._load_or_fail(thread)
    except ValueError as exc:
        raise RestartError(f"{exc};沒有清空") from exc
    if note.state == hand.DONE:
        raise RestartError(f"「{thread}」已經結案或被接走了;沒有清空")


def _wait_stopped(pane: str, limit: float) -> dict:
    """The agent once it has stayed stopped for QUIET_POLLS checks in a row."""
    deadline = time.monotonic() + limit
    quiet = 0
    while time.monotonic() < deadline:
        agent = _agent(pane)
        if not agent:
            raise RestartError(f"herdr 找不到窗格 {pane} 的 agent")
        quiet = quiet + 1 if agent.get("agent_status") in _STOPPED else 0
        if quiet >= QUIET_POLLS:
            return agent
        time.sleep(POLL_SECONDS)
    raise RestartError(f"窗格 {pane} 等了 {int(limit)} 秒還沒停下")


def input_empty(screen: str) -> bool:
    """Whether the input box (the last prompt line and what follows it up to its rule) holds no draft."""
    lines = screen.splitlines()
    starts = [index for index, line in enumerate(lines) if line.strip().startswith("❯")]
    if not starts:
        return False
    box = [lines[starts[-1]].strip()[1:]]
    for line in lines[starts[-1] + 1:]:
        if _RULE.match(line.strip()):
            break
        box.append(line)
    return not any(part.strip() for part in box)


def _type(pane: str, text: str) -> None:
    from .messaging import _herdr

    _herdr("pane", "send-text", pane, text, timeout=10.0)
    # 文字和 Enter 分開送:同一筆送進去時,Claude 會把 Enter 當成貼上內容的一部分
    time.sleep(0.5)
    _herdr("pane", "send-keys", pane, "Enter", timeout=10.0)


def _box_empty(pane: str, what: str) -> None:
    from .messaging import _herdr_text

    if not input_empty(_herdr_text("pane", "read", "--source", "visible", pane)):
        raise RestartError(f"窗格 {pane} 的輸入框有還沒送出的字;沒有{what}")


def restart(pane: str, session: str, pickup: str) -> None:
    agent = _wait_stopped(pane, TURN_LIMIT)
    if agent.get("agent") != "claude" or _session(agent) != session:
        raise RestartError(f"窗格 {pane} 裡已經不是寫交接的那段對話;沒有清空")
    _box_empty(pane, "清空,請自己 /clear")
    _type(pane, CLEAR)
    deadline = time.monotonic() + STEP_LIMIT
    while True:
        # 讀失敗(空字串)不算換新:不然 /clear 沒生效也會接著打 pickup
        now = _session(_agent(pane))
        if now and now != session:
            break
        if time.monotonic() > deadline:
            raise RestartError(f"窗格 {pane} 打了 {CLEAR} 但對話沒有換新;沒有接著 pickup")
        time.sleep(POLL_SECONDS)
    _wait_stopped(pane, STEP_LIMIT)
    # 清空後使用者可能馬上開始打字:草稿會跟 pickup 黏成同一則送出
    _box_empty(pane, f"打 {PICKUP},請自己接手")
    _type(pane, pickup)


def run_detached(args: list[str]) -> int:
    """The detached half: wait for the turn to end, then clear and pick up."""
    if len(args) != 3 or not args[2].startswith(PICKUP):
        return 1
    from .shared_hooks import _log

    try:
        restart(*args)
    except RestartError as exc:
        _log(COMMAND, str(exc))
        return 1
    return 0
