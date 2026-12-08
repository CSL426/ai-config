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
_DIM = re.compile(r"\x1b\[2m.*?(?=\x1b\[(?:0|22)?m|$)", re.MULTILINE)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _plain(screen: str) -> str:
    """The screen without dimmed text (suggestions) and without styling."""
    return _ANSI.sub("", _DIM.sub("", screen)).replace("\r", "")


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
    if not pane:
        raise RestartError("這個 session 不在 herdr 窗格裡;請自己 /clear,再 /acg pickup")
    agent = _agent(pane)
    if agent.get("agent") != "claude":
        raise RestartError(f"herdr 窗格 {pane} 裡不是 Claude Code;只有 Claude 能這樣清空接手")
    session = _session(agent)
    if not session:
        raise RestartError(f"herdr 讀不到窗格 {pane} 的 Claude session;請自己 /clear")
    _require_pending(thread)
    _take_lock(pane)
    # 清空前要確認窗格裡還是寫交接的這段對話:等的時候使用者可能 /exit 又 resume 了別段
    return spawn([COMMAND, pane, session, thread], pane)


def spawn(args: list, pane: str) -> str:
    """Start acg's hidden command `args` detached; frees the pane's lock if it cannot start."""
    environment = dict(os.environ)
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
    try:
        subprocess.Popen(command, **kwargs)
    except OSError as exc:
        _lock_path(pane).unlink(missing_ok=True)
        raise RestartError(f"沒辦法啟動背景程序:{exc}") from exc
    return pane


def _lock_path(pane: str) -> Path:
    from .autoupdate import state_dir

    return state_dir() / f"handoff-restart-{re.sub(r'[^A-Za-z0-9]', '_', pane)}.lock"


# 鎖比一次等待的上限還舊,就是上一個程序沒收尾就死了
_LOCK_STALE = TURN_LIMIT + 4 * STEP_LIMIT


def _take_lock(pane: str) -> None:
    """One restart per pane at a time: a second /clear would wipe the first one's pickup."""
    path = _lock_path(pane)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if time.time() - path.stat().st_mtime > _LOCK_STALE:
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError as exc:
        raise RestartError(f"窗格 {pane} 已經排了一次清空接手,還沒做完") from exc


def _require_pending(thread: str) -> None:
    """Refuse to clear when there is nothing waiting to be picked up."""
    from . import handoff as hand

    if not thread:
        try:
            waiting = hand.own_threads()
        except (OSError, ValueError) as exc:
            raise RestartError(f"{exc};沒有清空") from exc
        if not waiting:
            raise RestartError("這個 session 沒有待接的交接;先寫交接再清空")
        return
    try:
        note = hand._load_or_fail(thread)
    except (OSError, ValueError) as exc:
        raise RestartError(f"{exc};沒有清空") from exc
    # 檔名是線名轉出來的:api-v2 和 api/v2 會落在同一個檔,要確定是同一條線
    if note.thread != thread:
        raise RestartError(f"「{thread}」對到的是另一條線「{note.thread}」;沒有清空")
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
    """Whether the input box (the last prompt line and what follows it up to its rule) holds no draft.

    The screen may carry ANSI styling: Claude Code shows a suggested next
    prompt dimmed in an empty box, and that is not a draft.
    """
    lines = _plain(screen).splitlines()
    starts = [index for index, line in enumerate(lines) if line.strip().startswith("❯")]
    if not starts:
        return False
    box = [lines[starts[-1]].strip()[1:]]
    for line in lines[starts[-1] + 1:]:
        if _RULE.match(line.strip()):
            break
        box.append(line)
    return not any(part.strip() for part in box)


def _run(*args: str) -> "tuple[int, str]":
    """One herdr call by exit code: send-text and send-keys print nothing when they work."""
    import shutil

    binary = shutil.which("herdr")
    if binary is None:
        return 1, "herdr not found"
    try:
        done = subprocess.run(
            [binary, *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", stdin=subprocess.DEVNULL, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout + done.stderr).strip()


def report_failure(command: str, message: str, notify: bool = True) -> None:
    """Where a detached half ends up unheard: the hook log, and herdr's notification when it can."""
    from .shared_hooks import _log

    _log(command, message)
    if notify:
        # 通知只是多一個管道:舊版 herdr 沒有這個子指令、或根本沒裝,都不能讓收尾出錯
        _run("notification", "show", "acg", "--body", message)


def _type(pane: str, text: str) -> None:
    def sent(*args: str) -> None:
        code, output = _run(*args)
        if code != 0:
            raise RestartError(f"herdr 沒能送出 {args[1]} 到窗格 {pane}:{output[:200]}")

    sent("pane", "send-text", pane, text)
    # 文字和 Enter 分開送:同一筆送進去時,Claude 會把 Enter 當成貼上內容的一部分
    time.sleep(0.5)
    sent("pane", "send-keys", pane, "Enter")


def _still(pane: str, session: str) -> None:
    """Right before typing: the pane still holds that conversation, stopped, with an empty box."""
    agent = _agent(pane)
    if agent.get("agent") != "claude" or _session(agent) != session:
        raise RestartError(f"窗格 {pane} 裡已經不是預期的那段對話;沒有再打字")
    if agent.get("agent_status") not in _STOPPED:
        raise RestartError(f"窗格 {pane} 又開始跑了;沒有再打字")


def _box_empty(pane: str, what: str) -> None:
    from .messaging import _herdr_text

    screen = _herdr_text("pane", "read", "--source", "visible", "--format", "ansi", pane)
    if not input_empty(screen):
        raise RestartError(f"窗格 {pane} 的輸入框有還沒送出的字;沒有{what}")


def restart(pane: str, session: str, thread: str) -> None:
    agent = _wait_stopped(pane, TURN_LIMIT)
    if agent.get("agent") != "claude" or _session(agent) != session:
        raise RestartError(f"窗格 {pane} 裡已經不是寫交接的那段對話;沒有清空")
    # 等的這段時間裡,這條線可能已經被別的 session 接走
    _require_pending(thread)
    _box_empty(pane, "清空,請自己 /clear")
    _still(pane, session)
    _type(pane, CLEAR)
    deadline = time.monotonic() + STEP_LIMIT
    fresh = ""
    while True:
        # 讀失敗(空字串)不算換新:不然 /clear 沒生效也會接著打 pickup
        now = _session(_agent(pane))
        if now and now != session:
            fresh = now
            break
        if time.monotonic() > deadline:
            raise RestartError(f"窗格 {pane} 打了 {CLEAR} 但對話沒有換新;沒有接著 pickup")
        time.sleep(POLL_SECONDS)
    _wait_stopped(pane, STEP_LIMIT)
    # 清空後使用者可能馬上開始打字:草稿會跟 pickup 黏成同一則送出
    _box_empty(pane, f"打 {PICKUP},請自己接手")
    _still(pane, fresh)
    _type(pane, pickup_command(thread))


def run_detached(args: list[str]) -> int:
    """The detached half: wait for the turn to end, then clear and pick up."""
    if len(args) != 3 or not args[0] or not args[1]:
        return 1
    try:
        restart(*args)
    except RestartError as exc:
        report_failure(COMMAND, str(exc))
        return 1
    finally:
        _lock_path(args[0]).unlink(missing_ok=True)
    return 0
