"""After a handoff in a herdr pane: clear the conversation and pick the thread up again.

The user's cycle is handoff, /clear, /acg:pickup. A Claude session cannot
type its own slash commands, but herdr can type into its pane once the turn
that wrote the handoff is over. A detached process waits for that, checks
the input box is empty (text typed after a draft would be sent as part of
it, and /clear would not run), then types the two commands.
"""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import pane_agents

COMMAND = "__handoff-restart"
CLEAR = "/clear"
PICKUP = "/acg:pickup"
PROBE_SESSION = "__codex_status__"
ENTER_DELAY = pane_agents.ENTER_DELAY
STATUS_DELAY = 1.0
STATUS_KEY_DELAY = 0.3
STATUS_LIMIT = 10.0
POLL_SECONDS = 2.0
# 狀態要連續幾次都是停著才算這一輪真的結束:回報 idle 之後還可能接著跑下一步
QUIET_POLLS = pane_agents.QUIET_POLLS
TURN_LIMIT = 1800.0
STEP_LIMIT = 120.0
_STOPPED = {"idle", "done"}
_CODEX_NEW_PROMPT = "where should the new conversation run?"
_CODEX_NEW_CURRENT_WORKTREE = re.compile(
    r"›\s*1\.\s*use current git worktree\b",
    re.IGNORECASE,
)


class RestartError(Exception):
    pass


def _agent(pane: str) -> dict:
    from .messaging import _herdr

    got = _herdr("agent", "get", pane, timeout=10.0)
    agent = (got or {}).get("result", {}).get("agent")
    return agent if isinstance(agent, dict) else {}


def _session(agent: dict, pane: str = "") -> str:
    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind == pane_agents.AGY and pane:
        pid = pane_agents.pane_pid(pane, pane_agents.AGY)
        live = pane_agents.session_id(agent, pid)
        if live:
            return live
    from_herdr = pane_agents.herdr_session_id(agent)
    if from_herdr:
        if kind == pane_agents.CODEX and pane and pane_agents.pane_cwd(agent):
            pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
            if not pane_agents.verify_codex_session_cwd(from_herdr, agent, pid)[0]:
                return ""
        return from_herdr
    if kind is None or not pane:
        return ""
    pid = pane_agents.pane_pid(pane, kind)
    return pane_agents.session_id(agent, pid)


def pickup_command(
    thread: str = "", kind: "pane_agents.Kind | str" = pane_agents.CLAUDE,
) -> str:
    """What to type once the conversation is cleared.

    Without a thread, Claude pickup claims every thread this session's name
    left, which survives /clear. Codex and agy require an explicit thread name.
    """
    resolved = pane_agents.get_kind(kind) or pane_agents.CLAUDE
    return resolved.pickup_text(thread)


def schedule(thread: str = "") -> str:
    """Start the detached half for this session's herdr pane; returns the pane."""
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    codex_thread = pane_agents.codex_env_session()
    if codex_thread:
        # Codex 0.174+ 共用同一個 app-server daemon,HERDR_PANE_ID 會停在第一個開機的窗格:
        # 改依 CODEX_THREAD_ID 反查真正執行中的 Codex 窗格,絕不誤清別的窗格
        resolved = pane_agents.resolve_codex_pane(codex_thread, fallback_pane=pane)
        if not resolved:
            raise RestartError(
                "無法確認目前 Codex 對話所在的 herdr 窗格（有多個 Codex 共用背景程序）;請自己 /new 再接手"
            )
        pane = resolved
    elif not pane:
        raise RestartError("這個 session 不在 herdr 窗格裡;請自己清空對話再接手")
    agent = _agent(pane)
    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind is None:
        raise RestartError(
            f"herdr 窗格 {pane} 裡不是支援的 agent(僅支援 claude/codex/agy);無法自動清空接手"
        )
    try:
        kind.pickup_text(thread)
    except ValueError as exc:
        raise RestartError(str(exc)) from exc
    if codex_thread and kind == pane_agents.CODEX:
        session = codex_thread.lower()
    else:
        session = _session(agent, pane)
    if not session:
        if kind == pane_agents.CODEX:
            # Codex 的 herdr agent_session 不是每次都有:等這一輪結束後用 /status 讀取
            session = PROBE_SESSION
        else:
            raise RestartError(
                f"herdr 讀不到窗格 {pane} 的 {kind.name} session;請自己 {kind.new_command}"
            )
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


def input_empty(screen: str, tool: str = "claude") -> bool:
    """Whether the input box holds no user draft (delegates to pane_agents.input_empty)."""
    return pane_agents.input_empty(screen, tool)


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
    # 文字和 Enter 分開送,等 1.2 秒:agy 打斜線會跳選單,太快按 Enter 會被吃掉
    time.sleep(ENTER_DELAY)
    sent("pane", "send-keys", pane, "Enter")


def _codex_status_session(pane: str) -> str:
    """Open Codex `/status`, switch two tabs right to Session, parse UUID, then press Escape.

    Codex 0.174.0 opens `/status` on the Overview tab; pressing `Right` twice
    moves to the Session tab where `Session: <uuid>` is shown (Tab does not
    switch tabs). In short panes where the Session card scrolls (`↓`), press
    `Down` until `Session:` scrolls into view. Always closes with `Escape`.
    """
    from .messaging import _herdr_text

    _box_empty(pane, "讀取 /status", pane_agents.CODEX)
    _type(pane, "/status")
    deadline = time.monotonic() + STATUS_LIMIT
    found = ""
    try:
        time.sleep(STATUS_DELAY)
        for _ in range(2):
            _run("pane", "send-keys", pane, "Right")
            time.sleep(STATUS_KEY_DELAY)
        scrolls = 0
        while True:
            screen = _herdr_text("pane", "read", "--source", "visible", "--format", "ansi", pane)
            found = pane_agents.parse_codex_status_session(screen)
            if found or time.monotonic() >= deadline:
                break
            if "↓" in screen and scrolls < 8:
                _run("pane", "send-keys", pane, "Down")
                scrolls += 1
                time.sleep(STATUS_KEY_DELAY)
                continue
            time.sleep(STATUS_DELAY)
    finally:
        _run("pane", "send-keys", pane, "Escape")
        time.sleep(min(POLL_SECONDS, 0.5))
    return found


def _confirm_codex_new(pane: str) -> bool:
    """Confirm Codex 0.174+'s `/new` Git worktree picker on option 1 (current worktree)."""
    from .messaging import _herdr_text, _strip_ansi

    screen = _herdr_text("pane", "read", "--source", "visible", "--format", "ansi", pane)
    plain = _strip_ansi(screen)
    if _CODEX_NEW_PROMPT not in plain.lower():
        return False
    if not _CODEX_NEW_CURRENT_WORKTREE.search(plain):
        raise RestartError(
            f"窗格 {pane} 的 Codex /new 工作區選單未停在目前 worktree;沒有自動確認"
        )
    code, output = _run("pane", "send-keys", pane, "Enter")
    if code != 0:
        raise RestartError(f"herdr 沒能送出 send-keys 到窗格 {pane}:{output[:200]}")
    time.sleep(STATUS_DELAY)
    return True


def _same_session(left: str, right: str, kind: pane_agents.Kind) -> bool:
    if kind == pane_agents.CODEX:
        return left.lower() == right.lower()
    return left == right


def _still(
    pane: str,
    session: str,
    kind: "pane_agents.Kind | str" = pane_agents.CLAUDE,
    *,
    allow_empty_session: bool = False,
) -> None:
    """Right before typing: the pane still holds that conversation, stopped, with an empty box."""
    expected = pane_agents.get_kind(kind) or pane_agents.CLAUDE
    agent = _agent(pane)
    current = _session(agent, pane)
    if agent.get("agent") != expected.name or (
        not _same_session(current, session, expected)
        and not (allow_empty_session and not current)
    ):
        raise RestartError(f"窗格 {pane} 裡已經不是預期的那段對話;沒有再打字")
    if agent.get("agent_status") not in _STOPPED:
        raise RestartError(f"窗格 {pane} 又開始跑了;沒有再打字")


def _box_empty(
    pane: str, what: str, kind: "pane_agents.Kind | str" = pane_agents.CLAUDE,
) -> None:
    from .messaging import _herdr_text

    screen = _herdr_text("pane", "read", "--source", "visible", "--format", "ansi", pane)
    if not input_empty(screen, pane_agents._kind_name(kind)):
        raise RestartError(f"窗格 {pane} 的輸入框有還沒送出的字;沒有{what}")


def restart(pane: str, session: str, thread: str) -> None:
    agent = _wait_stopped(pane, TURN_LIMIT)
    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind is None:
        raise RestartError(f"窗格 {pane} 裡已經不是支援的 agent;沒有清空")
    try:
        pickup = kind.pickup_text(thread)
    except ValueError as exc:
        raise RestartError(str(exc)) from exc

    codex_probe = kind == pane_agents.CODEX and session == PROBE_SESSION
    allow_empty_before_new = codex_probe
    if codex_probe:
        _require_pending(thread)
        session = _codex_status_session(pane)
        if not session:
            raise RestartError(f"窗格 {pane} 讀不到 Codex 的 session id;沒有清空")
    else:
        current = _session(agent, pane)
        if not current and kind == pane_agents.CODEX:
            # 依 CODEX_THREAD_ID 排程但 herdr 沒帶 agent_session:用 /status 確認是同一段對話
            _require_pending(thread)
            probed = _codex_status_session(pane)
            if not probed or not _same_session(probed, session, kind):
                raise RestartError(f"窗格 {pane} 裡已經不是寫交接的那段對話;沒有清空")
            allow_empty_before_new = True
        else:
            if not _same_session(current, session, kind):
                raise RestartError(f"窗格 {pane} 裡已經不是寫交接的那段對話;沒有清空")
            # 等的這段時間裡,這條線可能已經被別的 session 接走
            _require_pending(thread)

    _box_empty(pane, f"清空,請自己 {kind.new_command}", kind)
    _still(pane, session, kind, allow_empty_session=allow_empty_before_new)
    _type(pane, kind.new_command)
    if kind == pane_agents.CODEX:
        # Codex 0.174+ 在 Git repo 裡打 /new 會先跳出 worktree 選擇畫面
        time.sleep(STATUS_DELAY)

    deadline = time.monotonic() + STEP_LIMIT
    fresh = ""
    probed_fresh = False
    confirmed_worktree = 0
    while True:
        # 讀失敗(空字串)不算換新:不然清空指令沒生效也會接著打 pickup
        now_agent = _agent(pane)
        now = _session(now_agent, pane)
        if now and not _same_session(now, session, kind):
            fresh = now
            break
        if (
            kind == pane_agents.CODEX
            and now_agent.get("agent") == kind.name
            and confirmed_worktree < 2
            and _confirm_codex_new(pane)
        ):
            confirmed_worktree += 1
            if time.monotonic() > deadline:
                raise RestartError(
                    f"窗格 {pane} 打了 {kind.new_command} 但對話沒有換新;沒有接著 pickup"
                )
            continue
        if (
            not now
            and kind == pane_agents.CODEX
            and now_agent.get("agent") == kind.name
            and now_agent.get("agent_status") in _STOPPED
        ):
            probed = _codex_status_session(pane)
            if probed and not _same_session(probed, session, kind):
                fresh = probed
                probed_fresh = True
                break
        if time.monotonic() > deadline:
            raise RestartError(
                f"窗格 {pane} 打了 {kind.new_command} 但對話沒有換新;沒有接著 pickup"
            )
        time.sleep(POLL_SECONDS)
    _wait_stopped(pane, STEP_LIMIT)
    # 清空後使用者可能馬上開始打字:草稿會跟 pickup 黏成同一則送出
    _box_empty(pane, f"打 {pickup},請自己接手", kind)
    _still(pane, fresh, kind, allow_empty_session=probed_fresh)
    _type(pane, pickup)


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
