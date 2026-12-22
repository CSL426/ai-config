"""After a handoff in a herdr pane: clear the conversation and pick the thread up again.

The user's cycle is handoff, /clear, /acg:pickup. A session cannot type its
own slash commands, but herdr can type into its pane once the turn that
wrote the handoff is over. A detached process waits for that, then, holding
the pane's lock, confirms the pane still holds the conversation that wrote
the handoff, types the new-conversation command, waits for a fresh
conversation, and types the pickup. Every keystroke goes through
`pane_driver`, which refuses on a draft, a busy or blocked agent, or a
different conversation.
"""

import contextlib
import json
import os
import re
import time
from collections.abc import Iterator
from pathlib import Path

from . import pane_agents, pane_driver, paths, transcripts

COMMAND = "__handoff-restart"
CLEAR = "/clear"
PICKUP = "/acg:pickup"
POLL_SECONDS = 2.0
# 狀態要連續幾次都是停著才算這一輪真的結束:回報 idle 之後還可能接著跑下一步
QUIET_POLLS = pane_agents.QUIET_POLLS
TURN_LIMIT = 1800.0
STEP_LIMIT = 120.0
# 換新、換版重開加上接手本身都算進去;超過還沒接走,就是中途停了
OWED_GRACE = 600.0
OWED_KEEP = 7 * 86400.0
_STOPPED = pane_driver.STOPPED

# 交接、改名、重開共用 pane_driver 的錯誤:呼叫端一個 except 就接得住所有拒絕
RestartError = pane_driver.PaneError


def _agent(pane: str) -> dict:
    """herdr's agent record for display; {} when there is none or herdr did not answer.

    Never use this to decide whether to type: `pane_driver.agent` tells
    "no agent" apart from "herdr did not answer".
    """
    with contextlib.suppress(pane_driver.PaneError):
        return pane_driver.agent(pane) or {}
    return {}


def _session(agent: dict, pane: str = "") -> str:
    """The conversation a Claude or agy pane holds, without typing; '' for Codex or unknown."""
    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind is None or kind == pane_agents.CODEX:
        return ""
    pid = pane_agents.pane_pid(pane, kind) if pane else None
    return pane_driver.current_session(pane, agent, kind, pid)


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
    codex_thread = pane_agents.codex_env_session()
    pane = pane_driver.self_pane()
    if not pane:
        if codex_thread:
            raise RestartError(
                "無法確認目前 Codex 對話所在的 herdr 窗格(有多個 Codex 共用背景程序);請自己 /new 再接手"
            )
        raise RestartError("這個 session 不在 herdr 窗格裡;請自己清空對話再接手")
    agent = pane_driver.agent(pane)
    kind = pane_agents.get_kind(str((agent or {}).get("agent") or ""))
    if agent is None or kind is None:
        raise RestartError(
            f"herdr 窗格 {pane} 裡不是支援的 agent(僅支援 claude/codex/agy);無法自動清空接手"
        )
    try:
        kind.pickup_text(thread)
    except ValueError as exc:
        raise RestartError(str(exc)) from exc
    if kind == pane_agents.CODEX:
        # Codex 的對話只認 CODEX_THREAD_ID:herdr 的值可能是別格的,背景程序之後讀到的也可能已換過
        if not codex_thread:
            raise RestartError(f"讀不到窗格 {pane} 這段 Codex 對話的 id;請自己 /new 再接手")
        # 背景程序要用 /status 確認對話,那需要窗格裡的 Codex 行程
        if pane_agents.pane_pid(pane, kind) is None:
            raise RestartError(f"找不到窗格 {pane} 的 Codex 行程;請自己 /new 再接手")
        session = codex_thread.lower()
    elif kind == pane_agents.AGY and not _presence_readable(pane, kind):
        raise RestartError(
            f"讀不到窗格 {pane} 的 Antigravity 即時對話鎖（presence lock），"
            f"清空後無法確認新對話；請自己 {kind.new_command} 再接手"
        )
    else:
        session = _session(agent, pane)
    if not session:
        raise RestartError(f"herdr 讀不到窗格 {pane} 的 {kind.name} session;請自己 {kind.new_command}")
    _require_pending(thread)
    pane_driver.claim_schedule(pane)
    # 清空前要確認窗格裡還是寫交接的這段對話:等的時候使用者可能 /exit 又 resume 了別段
    return pane_driver.spawn_detached([COMMAND, pane, session, thread], pane)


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
        try:
            agent = pane_driver.agent(pane)
        except pane_driver.HerdrUnavailable:
            agent, quiet = {}, 0
        if agent is None:
            raise RestartError(f"herdr 找不到窗格 {pane} 的 agent")
        quiet = quiet + 1 if agent.get("agent_status") in _STOPPED else 0
        if quiet >= QUIET_POLLS:
            return agent
        time.sleep(POLL_SECONDS)
    raise RestartError(f"窗格 {pane} 等了 {int(limit)} 秒還沒停下")


def input_empty(screen: str, tool: str = "claude") -> bool:
    """Whether the input box holds no user draft (delegates to pane_agents.input_empty)."""
    return pane_agents.input_empty(screen, tool)


def report_failure(command: str, message: str, notify: bool = True) -> None:
    """Where a detached half ends up unheard: the hook log, and herdr's notification when it can."""
    from .shared_hooks import _log

    _log(command, message)
    if notify:
        # 通知只是多一個管道:舊版 herdr 沒有這個子指令、或根本沒裝,都不能讓收尾出錯
        pane_driver.notify(message)


# ─── cleared, pickup still owed ───────────────────────────────


def _owed_dir() -> Path:
    from .autoupdate import state_dir

    return state_dir() / "pickup-owed"


class _Owed:
    """One clear-and-pickup on disk, from before the clear until its threads are claimed.

    Written up front because a killed process reports nothing, and one file
    per run so panes working at the same time never rewrite each other's.
    Typing the pickup does not settle it; only the handoff itself does.
    """

    def __init__(self, pane: str, thread: str) -> None:
        self.path = _owed_dir() / f"{time.time_ns()}-{re.sub(r'[^A-Za-z0-9]', '_', pane)}.json"
        self.entry = {
            "pane": pane, "at": time.time(), "threads": _waiting_threads(thread),
            "cleared": False, "typed": False, "reason": "",
        }
        self.save()

    def save(self, **changes: "bool | str") -> None:
        self.entry.update(changes)
        if not self.entry["threads"]:
            return
        # 提醒只是輔助:寫不進去不能擋住接手本身,也不能蓋掉真正的錯誤
        with contextlib.suppress(OSError, ValueError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.entry), encoding="utf-8")
            os.replace(temporary, self.path)

    def forget(self) -> None:
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)


def _waiting_threads(thread: str) -> list[list[str]]:
    """[project, thread, updated] of what the pickup will claim."""
    from . import handoff as hand

    try:
        notes = [hand._load_or_fail(thread)] if thread else hand.own_threads()
    except (OSError, ValueError):
        return []
    return [[note.project, note.thread, note.updated] for note in notes]


@contextlib.contextmanager
def _pickup_owed(pane: str, thread: str) -> Iterator[_Owed]:
    owed = _Owed(pane, thread)
    try:
        yield owed
    except Exception as exc:
        if not owed.entry["cleared"] and not isinstance(exc, pane_driver.HerdrUnavailable):
            # 打字前就被拒絕,對話原封不動。herdr 沒回應則可能已經送到,要留著
            owed.forget()
        else:
            owed.save(reason=" ".join(str(exc).split())[:300] or type(exc).__name__)
        raise
    owed.save(typed=True)


def _read_owed(path: Path) -> "dict | None":
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("threads"), list):
        return None
    if not isinstance(entry.get("pane"), str) or not isinstance(entry.get("at"), (int, float)):
        return None
    if not all(
        isinstance(item, list) and len(item) == 3 and all(isinstance(part, str) for part in item)
        for item in entry["threads"]
    ):
        return None
    return entry


def missed_pickups() -> list[tuple[str, list[str], str]]:
    """(pane, threads, reason) for clears whose handoff nobody has claimed since."""
    from . import handoff as hand

    paths_ = sorted(_owed_dir().glob("*.json"))
    if not paths_:
        return []
    notes = {(note.project, note.thread): note for note in hand.load_all()}
    missed: dict[tuple[str, tuple[str, ...]], str] = {}
    for path in paths_:
        entry = _read_owed(path)
        if entry is None or time.time() - entry["at"] > OWED_KEEP:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            continue
        waiting, settled = [], 0
        for project, thread, updated in entry["threads"]:
            note = notes.get((project, thread))
            # 沒讀到筆記不等於接走了:先不提醒,也不刪
            if note is not None and (note.state == hand.DONE or note.updated != updated):
                settled += 1
            elif note is not None:
                waiting.append(thread)
        if settled == len(entry["threads"]):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            continue
        reason = str(entry.get("reason") or "")
        if not waiting or (not reason and time.time() - entry["at"] < OWED_GRACE):
            continue
        missed[(entry["pane"], tuple(waiting))] = reason or (
            "已送出接手指令,但沒有接走" if entry.get("typed") else "背景程序沒做完就結束了"
        )
    return [(pane, list(threads), reason) for (pane, threads), reason in missed.items()]


def _presence_readable(pane: str, kind: pane_agents.Kind) -> bool:
    """Whether the live conversation of an Antigravity pane can be read: /proc, or on Windows the OS."""
    if pane_agents._is_proc_available(pane_agents.PROC_ROOT):
        return True
    pid = pane_agents.pane_pid(pane, kind)
    return pid is not None and bool(pane_agents.agy_presence_session(pid))


def identity(pane: str, agent: dict, kind: pane_agents.Kind) -> "tuple[str, int | None]":
    """(conversation, pid) the pane holds now; Codex is read with `/status`, which types.

    Without /proc, Claude uses its session record / herdr value and Codex uses
    herdr's foreground pid + `/status`; Antigravity requires `/proc` for its
    live presence lock.
    """
    if kind == pane_agents.AGY and not _presence_readable(pane, kind):
        raise RestartError(
            f"讀不到窗格 {pane} 的 Antigravity 即時對話鎖（presence lock），無法確認新對話"
        )
    pid = pane_agents.pane_pid(pane, kind)
    if kind == pane_agents.CODEX:
        if pid is None:
            raise RestartError(f"找不到窗格 {pane} 的 Codex 行程,無法確認它的對話")
        return pane_driver.codex_status_session(pane, pid), pid
    return pane_driver.current_session(pane, agent, kind, pid), pid


def _same(left: str, right: str, kind: pane_agents.Kind) -> bool:
    return pane_driver._same(left, right, kind.name)


def _fresh_session(
    pane: str, kind: pane_agents.Kind, old: str, pid: "int | None", recorded: str = "",
) -> str:
    """Wait until the pane holds a conversation other than `old`; returns it.

    `recorded` is what the pane's process had on record before the clear. For
    a conversation in the background that is an older id than `old`, and
    falling back to it is not a new conversation either.

    A Codex pane may still be drawing the `/new` worktree picker, or herdr may
    not answer for a moment: those are retried until the deadline. A pane
    whose agent left or whose picker points elsewhere ends the wait.
    """
    deadline = time.monotonic() + STEP_LIMIT
    pickers = 0
    while True:
        now = ""
        try:
            agent = pane_driver.agent(pane)
            if agent is None or agent.get("agent") != kind.name:
                raise RestartError(f"窗格 {pane} 打了 {kind.new_command} 後 agent 不見了;沒有接著 pickup")
            if kind == pane_agents.CODEX and pid is not None:
                if pickers < 2 and pane_driver.confirm_codex_new_picker(pane, pid):
                    pickers += 1
                    continue
                if agent.get("agent_status") in _STOPPED:
                    now = pane_driver.codex_status_session(pane, pid)
            else:
                now = pane_driver.current_session(pane, agent, kind, pid)
        except (pane_driver.HerdrUnavailable, pane_driver.PaneNotReady):
            # herdr 一時沒回答、選單還在畫、/status 還沒開:都不算換新,等下一輪
            now = ""
        # 讀失敗(空字串)不算換新:不然清空指令沒生效也會接著打 pickup
        if now and not _same(now, old, kind) and now != recorded:
            return now
        if time.monotonic() > deadline:
            raise RestartError(f"窗格 {pane} 打了 {kind.new_command} 但對話沒有換新;沒有接著 pickup")
        time.sleep(POLL_SECONDS)


def restart(pane: str, session: str, thread: str) -> None:
    agent = _wait_stopped(pane, TURN_LIMIT)
    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind is None:
        raise RestartError(f"窗格 {pane} 裡已經不是支援的 agent;沒有清空")
    try:
        pickup = kind.pickup_text(thread)
    except ValueError as exc:
        raise RestartError(str(exc)) from exc

    # 從確認身分到打完 pickup 都握著這一格的鎖:acg msg、重開、換帳號都插不進來
    with pane_driver.pane_lock(pane):
        current, pid = identity(pane, agent, kind)
        if not current or not _same(current, session, kind):
            raise RestartError(f"窗格 {pane} 裡已經不是寫交接的那段對話;沒有清空")
        # 等的這段時間裡,這條線可能已經被別的 session 接走
        _require_pending(thread)
        name = _relaunch_name(kind, pid, thread)
        recorded = str(pane_agents.claude_session_record(pid).get("sessionId") or "")
        with _pickup_owed(pane, thread) as owed:
            if name is not None and pid is not None:
                # 窗格跑的是舊版:/clear 只換對話、不換程式。結束它,用新版開全新的對話再接手
                _relaunch(pane, kind, agent, session, pid, thread, name, owed)
                return
            pane_driver.type_into_agent(pane, kind, session, kind.new_command, pid=pid)
            owed.save(cleared=True)
            if kind == pane_agents.CODEX:
                # Codex 0.174+ 在 Git repo 裡打 /new 會先跳出 worktree 選擇畫面,等它畫出來
                time.sleep(pane_driver.STATUS_DELAY)
            fresh = _fresh_session(pane, kind, session, pid, recorded)
            _wait_stopped(pane, STEP_LIMIT)
            # 清空後使用者可能馬上開始打字:草稿會跟 pickup 黏成同一則送出,type_into_agent 會拒絕
            pane_driver.type_into_agent(pane, kind, fresh, pickup, pid=pid)


def _relaunch_name(kind: pane_agents.Kind, pid: "int | None", thread: str) -> "str | None":
    """The session name to give the fresh process when this pane runs an old binary, else None.

    None keeps today's /clear: the binary is current, or this machine cannot
    tell (no /proc), or a Claude pickup without a thread has no name to carry
    over, because a fresh Claude has none and a bare pickup claims by name.
    "" means relaunch with nothing to rename (an explicit thread, or Codex/agy).
    """
    if pid is None or not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
        return None
    if pane_agents.pane_stale(kind, pid) is not True:
        return None
    if kind != pane_agents.CLAUDE:
        return ""
    record = pane_agents.claude_session_record(pid)
    if transcripts.continued_elsewhere(str(record.get("sessionId") or "")):
        # 對話在背景 session 裡:這個行程只負責顯示,名字是舊的,結束它也換不到新版
        return None
    if thread:
        return ""
    return str(record.get("name") or "").strip() or None


def _relaunch(
    pane: str, kind: pane_agents.Kind, agent: dict, session: str, pid: int, thread: str, name: str,
    owed: _Owed,
) -> None:
    """Exit the old binary, start a fresh conversation on the new one, name it, pick up.

    Until pickup runs the thread stays unclaimed, so a failure after the exit
    tries to resume the old conversation (exiting the new binary first only
    when it is idle with an empty box) and reports what actually happened,
    with the resume command when the pane needs a person; the handoff can be
    picked up again either way.
    """
    from . import agents_restart, rc_autostart

    terminal = str(pane_driver.pane_info(pane).get("terminal_id") or "")
    if not terminal:
        raise RestartError(f"讀不到窗格 {pane} 的終端 id;沒有重開")
    cenv = pane_agents.codex_env(pid) if kind == pane_agents.CODEX else {}
    bridge = agents_restart._bridge(kind, pid)
    rc = kind == pane_agents.CLAUDE and (bool(bridge) or rc_autostart.enabled())
    agent_name = agents_restart._valid_agent_name(agent)
    home = cenv.get("CODEX_HOME") or (str(paths.CODEX_HOME) if kind == pane_agents.CODEX else "")
    fresh_cmd = kind.fresh_command(home=home, sqlite_home=cenv.get("CODEX_SQLITE_HOME", ""), rc=rc)
    back = agents_restart._resume_command(kind, session, cenv, bridge, force_rc=rc)

    try:
        pane_driver.exit_agent(pane, kind, session, pid)
    except pane_driver.ExitNotConfirmed as exc:
        # 舊程式可能晚一點才結束:等到它離開就接回原本的對話,不留一個空 shell
        if not pane_driver.wait_for_shell(pane, pid):
            raise RestartError(f"{exc};沒有換版,窗格維持原狀") from exc
        owed.save(cleared=True)
        outcome = _put_back(pane, kind, session, bridge, back, pid, terminal, rc)
        raise RestartError(f"窗格 {pane} 換新版重開失敗({exc});{outcome}") from exc
    owed.save(cleared=True)
    try:
        pane_driver.type_into_shell(pane, fresh_cmd, pid, terminal=terminal)
        started, err = pane_driver.wait_settled(pane, kind, agents_restart.RESUME_TIMEOUT)
        if started is None:
            raise RestartError(f"新版沒有起來:{err}")
        new_pid = pane_agents.pane_pid(pane, kind)
        if new_pid is None:
            raise RestartError("新版起來後找不到窗格裡的行程")
        fresh = agents_restart._identity(pane, started, kind, new_pid)
        if not fresh or _same(fresh, session, kind):
            raise RestartError("新版沒有開出新的對話")
        if rc:
            rc_err = agents_restart._verify_claude_rc(pane, "")
            if rc_err:
                raise RestartError(f"新版的 Remote Control 沒開:{rc_err}")
    except RestartError as exc:
        outcome = _put_back(pane, kind, session, bridge, back, pid, terminal, rc)
        raise RestartError(f"窗格 {pane} 換新版重開失敗({exc});{outcome}") from exc
    agents_restart._restore_agent_name(pane, agent_name)
    if name:
        # 新的 Claude 沒有名字:取回原本的名字,不帶線名的 pickup 才認得出是自己的線
        pane_driver.type_into_agent(pane, kind, fresh, f"/rename {name}", pid=new_pid)
        _wait_stopped(pane, STEP_LIMIT)
    pane_driver.type_into_agent(pane, kind, fresh, kind.pickup_text(thread), pid=new_pid)


def _put_back(
    pane: str, kind: pane_agents.Kind, session: str, bridge: str, back: str,
    old_pid: int, terminal: str, rc: bool,
) -> str:
    """Resume the old conversation after a failed relaunch; what to tell the user, truthfully."""
    from . import agents_restart

    # 新版可能已經起來(對話不對、RC 沒開):只有閒著、輸入框空的才結束它,卡住的不碰
    blocker = agents_restart._before_retry(pane, kind, session)
    if blocker:
        return f"沒能接回原本的對話({blocker});請在窗格 {pane} 手動執行:{back}"
    err = agents_restart._resume_and_verify(
        pane, kind, session, bridge, back, old_pid, terminal, force_rc=rc,
    )
    if err:
        agents_restart._ensure_not_bare_shell(pane, back, old_pid, terminal)
        return f"接回原本的對話沒有確認成功({err});請到窗格 {pane} 確認,必要時手動執行:{back}"
    return "已接回原本的對話"


def _restart_after_background(pane: str, session: str, thread: str) -> None:
    """`restart`, tried again while the old Claude will not exit for its background work.

    Only the relaunch of an old binary types /exit; when Claude asks about
    its background work the question is cancelled, nothing else was typed,
    so trying the whole step again later is safe. The work is never stopped.
    """
    from . import agents_restart

    deadline: float | None = None
    while True:
        try:
            restart(pane, session, thread)
            return
        except pane_driver.BackgroundWorkRunning as exc:
            now = time.monotonic()
            if deadline is None:
                deadline = now + agents_restart.BACKGROUND_WAIT_LIMIT
            if now + agents_restart.BACKGROUND_RETRY_SECONDS > deadline:
                raise RestartError(
                    f"{exc};等了 {int(agents_restart.BACKGROUND_WAIT_LIMIT // 60)} 分鐘背景工作還沒做完,"
                    "沒有換版也沒有清空,窗格維持原狀"
                ) from exc
            pane_driver.renew_schedule(pane)
            time.sleep(agents_restart.BACKGROUND_RETRY_SECONDS)


def run_detached(args: list[str]) -> int:
    """The detached half: wait for the turn to end, then clear and pick up."""
    if len(args) != 3 or not args[0] or not args[1]:
        return 1
    try:
        _restart_after_background(*args)
    except RestartError as exc:
        report_failure(COMMAND, str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001  # 背景程序沒有 stderr:不回報就等於清空後無聲停住
        report_failure(COMMAND, f"窗格 {args[0]} 清空接手時發生未預期的錯誤({type(exc).__name__}: {exc})")
        return 1
    finally:
        pane_driver.release_schedule(args[0])
    return 0
