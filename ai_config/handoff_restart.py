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
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from . import pane_agents, pane_driver, paths, transcripts

if TYPE_CHECKING:
    from .agents_restart import RestartOutcome
    from .handoff import Handoff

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

EFFORTS = ("low", "medium", "high", "xhigh", "max")
# 漏打 --model 的值時,下一個窗格編號不能被當成模型名稱
_PANE_ID = re.compile(r"w[0-9A-Za-z]+:[pt][0-9A-Za-z]+")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,99}")
# 空對話裡的 /model、/effort 幾乎立刻有結果;等更久只會是跳出了選單
SETTING_LIMIT = 30.0

# 交接、改名、重開共用 pane_driver 的錯誤:呼叫端一個 except 就接得住所有拒絕
RestartError = pane_driver.PaneError


class Unfinished(RestartError):
    """The pane was already cleared (or its agent told to leave) when this went wrong."""



@dataclass(frozen=True)
class Setup:
    """Model and effort to switch to between the clear and the pickup; '' keeps the current one.

    After the clear because another model cannot reuse the prompt cache: a
    switch before the handoff is written re-reads the whole conversation.
    Effort after model because Claude keeps an effort level per model.
    """

    model: str = ""
    effort: str = ""

    def __bool__(self) -> bool:
        return bool(self.model or self.effort)

    def __str__(self) -> str:
        parts = [f"模型 {self.model}" if self.model else "", f"effort {self.effort}" if self.effort else ""]
        return "、".join(part for part in parts if part)

    def problem(self) -> str:
        """Why these values cannot be typed; '' when they can. Whether the model exists only Claude knows."""
        if self.model and (not _MODEL.fullmatch(self.model) or _PANE_ID.fullmatch(self.model)):
            return f"模型名稱不對:{self.model}"
        if self.effort and self.effort not in EFFORTS:
            return f"effort 只能是 {'、'.join(EFFORTS)},不是 {self.effort}"
        return ""


KEEP = Setup()


def take_setup(args: list[str]) -> "tuple[list[str], Setup]":
    """Split `--model X` / `--effort Y` (or `--model=X`) from the other arguments."""
    rest: list[str] = []
    values = {"--model": "", "--effort": ""}
    queue = list(args)
    while queue:
        token = queue.pop(0)
        name, equals, value = token.partition("=")
        if name not in values:
            rest.append(token)
            continue
        if not equals:
            value = queue.pop(0) if queue else ""
        if not value or value.startswith("-"):
            raise RestartError(f"{name} 後面要接值")
        if values[name]:
            raise RestartError(f"{name} 只能給一次")
        values[name] = value
    setup = Setup(values["--model"], values["--effort"])
    if problem := setup.problem():
        raise RestartError(problem)
    return rest, setup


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


def schedule(thread: str = "", setup: Setup = KEEP) -> str:
    """Start the detached half for this session's herdr pane; returns the pane."""
    if problem := setup.problem():
        raise RestartError(problem)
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
    if setup and kind != pane_agents.CLAUDE:
        raise RestartError(f"--model、--effort 只支援 Claude 窗格,這格是 {kind.name};沒有清空")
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
    return pane_driver.spawn_detached([COMMAND, pane, session, thread, setup.model, setup.effort], pane)


def left_by(session: str) -> "list[Handoff]":
    """Live threads this conversation wrote, whatever project they are filed under."""
    from . import handoff as hand

    return [
        note for note in hand.load_all()
        if note.state != hand.DONE and note.author and note.author.lower() == session.lower()
    ]


def _require_pending(thread: str, author: str = "") -> None:
    """Refuse to clear when there is nothing waiting to be picked up.

    `author` is set when another pane is being cleared: this process's own
    session name says nothing about what that pane left.
    """
    from . import handoff as hand

    if author:
        # 同名的線可能已經被接走、又由別人重寫:只認這段對話自己寫的
        if not any(note.thread == thread or not thread for note in left_by(author)):
            raise RestartError("這段對話沒有待接的交接;沒有清空")
        return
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

    def __init__(self, pane: str, thread: str, author: str = "") -> None:
        self.path = _owed_dir() / f"{time.time_ns()}-{re.sub(r'[^A-Za-z0-9]', '_', pane)}.json"
        self.entry = {
            "pane": pane, "at": time.time(), "threads": _waiting_threads(thread, author),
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


def _waiting_threads(thread: str, author: str = "") -> list[list[str]]:
    """[project, thread, updated] of what the pickup will claim."""
    from . import handoff as hand

    try:
        if thread:
            notes = [hand._load_or_fail(thread)]
        else:
            notes = left_by(author) if author else hand.own_threads()
    except (OSError, ValueError):
        return []
    return [[note.project, note.thread, note.updated] for note in notes]


@contextlib.contextmanager
def _pickup_owed(pane: str, thread: str, author: str = "") -> Iterator[_Owed]:
    owed = _Owed(pane, thread, author)
    try:
        yield owed
    except Exception as exc:
        if not owed.entry["cleared"] and not isinstance(exc, pane_driver.HerdrUnavailable):
            # 打字前就被拒絕,對話原封不動。herdr 沒回應則可能已經送到,要留著
            owed.forget()
        else:
            message = str(exc) or type(exc).__name__
            if isinstance(exc, pane_driver.PaneNotReady):
                # 「還沒準備好」本來代表什麼都沒動
                message = f"窗格 {pane} 已清空但沒有接手:{message}"
            owed.save(reason=" ".join(message.split())[:300])
            if isinstance(exc, RestartError):
                raise Unfinished(message) from exc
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


def _switch(pane: str, session: str, pid: "int | None", command: str, value: str, accepted: str) -> None:
    """Type one setting and read Claude's own answer to it back from the conversation."""
    before = len(transcripts.command_results(session, command))
    pane_driver.type_into_agent(pane, pane_agents.CLAUDE, session, f"{command} {value}", pid=pid)
    deadline = time.monotonic() + SETTING_LIMIT
    while True:
        results = transcripts.command_results(session, command)[before:]
        answers = [answer for args, answer in results if args == value]
        if answers:
            answer = " ".join(answers[-1].split())
            if answer.startswith(accepted):
                return
            raise RestartError(f"{command} {value} 沒有生效:{answer[:200] or '沒有訊息'}")
        if time.monotonic() > deadline:
            raise RestartError(f"{command} {value} 打了 {int(SETTING_LIMIT)} 秒沒有結果,可能停在選單")
        time.sleep(POLL_SECONDS)


def _apply_setup(pane: str, session: str, pid: "int | None", setup: Setup) -> None:
    """Switch model, then effort, in the empty conversation; raises before any pickup if one is refused.

    Picking up anyway would run the whole thread on the wrong model, while
    an empty conversation costs nothing and leaves the handoff waiting.
    """
    try:
        if setup.model:
            _switch(pane, session, pid, "/model", setup.model, "Set model to ")
            _wait_stopped(pane, STEP_LIMIT)
        if setup.effort:
            _switch(pane, session, pid, "/effort", setup.effort, f"Set effort level to {setup.effort} ")
            _wait_stopped(pane, STEP_LIMIT)
    except RestartError as exc:
        raise RestartError(
            f"窗格 {pane} 已清空但沒有接手:{exc}。交接還在;到那格設好後執行 /acg:pickup"
        ) from exc


def restart(
    pane: str, session: str, thread: str, setup: Setup = KEEP, *, author: str = "",
) -> None:
    # 別的窗格不等:等它忙完,就表示它有了交接裡沒有的進度
    agent = _idle_now(pane) if author else _wait_stopped(pane, TURN_LIMIT)
    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind is None:
        raise RestartError(f"窗格 {pane} 裡已經不是支援的 agent;沒有清空")
    if setup and kind != pane_agents.CLAUDE:
        raise RestartError(f"窗格 {pane} 是 {kind.name},不支援換模型或 effort;沒有清空")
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
        _require_pending(thread, author)
        if author:
            _require_latest(pane, author)
        name = _relaunch_name(kind, pid, thread)
        recorded = str(pane_agents.claude_session_record(pid).get("sessionId") or "")
        with _pickup_owed(pane, thread, author) as owed:
            if name is not None and pid is not None:
                # 窗格跑的是舊版:/clear 只換對話、不換程式。結束它,用新版開全新的對話再接手
                _relaunch(pane, kind, agent, session, pid, thread, name, owed, setup)
                return
            pane_driver.type_into_agent(pane, kind, session, kind.new_command, pid=pid)
            owed.save(cleared=True)
            if kind == pane_agents.CODEX:
                # Codex 0.174+ 在 Git repo 裡打 /new 會先跳出 worktree 選擇畫面,等它畫出來
                time.sleep(pane_driver.STATUS_DELAY)
            fresh = _fresh_session(pane, kind, session, pid, recorded)
            _wait_stopped(pane, STEP_LIMIT)
            _apply_setup(pane, fresh, pid, setup)
            # 清空後使用者可能馬上開始打字:草稿會跟 pickup 黏成同一則送出,type_into_agent 會拒絕
            pane_driver.type_into_agent(pane, kind, fresh, pickup, pid=pid)


def _relaunch_name(kind: pane_agents.Kind, pid: "int | None", thread: str) -> "str | None":
    """The session name to give the fresh process when this pane runs an old binary, else None.

    None keeps today's /clear: the binary is current, or this machine cannot
    tell (no /proc), or a Claude pickup without a thread has no name to carry
    over, because a fresh Claude has none and a bare pickup claims by name.
    "" means relaunch with nothing to rename (nobody named the session, or Codex/agy).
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
    name = str(record.get("name") or "").strip()
    if not thread:
        return name or None
    # 指定線名就接得回來,但名字還是要帶:沒有名字的新對話會被 Claude 拿線名當標題,
    # session 的名稱就跑掉了(2026-12-22)。Claude 自己取的標題不算名字
    from .session_naming import chosen_name

    return chosen_name(record) if record.get("nameSource", "user") == "user" else ""


def _relaunch(
    pane: str, kind: pane_agents.Kind, agent: dict, session: str, pid: int, thread: str, name: str,
    owed: _Owed, setup: Setup = KEEP,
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
        # /exit 已經打進去了,它之後還是可能離開:這條線要繼續追蹤
        owed.save(cleared=True)
        # 舊程式可能晚一點才結束:等到它離開就接回原本的對話,不留一個空 shell
        if not pane_driver.wait_for_shell(pane, pid):
            raise RestartError(f"{exc};沒有換版,窗格維持原狀") from exc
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
        # 新的 Claude 沒有名字:取回原本的名字,不帶線名的 pickup 也才認得出是自己的線
        pane_driver.type_into_agent(pane, kind, fresh, f"/rename {name}", pid=new_pid)
        _wait_stopped(pane, STEP_LIMIT)
    _apply_setup(pane, fresh, new_pid, setup)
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


def _restart_after_background(pane: str, session: str, thread: str, setup: Setup = KEEP) -> None:
    """`restart`, tried again while the old Claude will not exit for its background work.

    Only the relaunch of an old binary types /exit; when Claude asks about
    its background work the question is cancelled, nothing else was typed,
    so trying the whole step again later is safe. The work is never stopped.
    """
    from . import agents_restart

    deadline: float | None = None
    while True:
        try:
            restart(pane, session, thread, setup)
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
    # 1.0.190 以前只傳三個:更新的當下可能正好是舊版排的、新版來跑
    if len(args) not in (3, 5) or not args[0] or not args[1]:
        return 1
    pane, session, thread, model, effort = [*args, "", ""][:5]
    if Setup(model, effort).problem():
        return 1
    try:
        _restart_after_background(pane, session, thread, Setup(model, effort))
    except RestartError as exc:
        report_failure(COMMAND, str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001  # 背景程序沒有 stderr:不回報就等於清空後無聲停住
        report_failure(COMMAND, f"窗格 {args[0]} 清空接手時發生未預期的錯誤({type(exc).__name__}: {exc})")
        return 1
    finally:
        pane_driver.release_schedule(args[0])
    return 0


# ─── other panes ──────────────────────────────────────────────


def restart_others(
    panes: list[str], setup: Setup, *, dry_run: bool = False,
) -> "Iterator[RestartOutcome]":
    """Clear and pick up again in each of these panes, one after another, reporting each as it ends.

    Meant for a lead switching several Claude panes at once: whatever is not
    plainly ready (busy, a draft, no handoff, newer work than the handoff)
    is skipped with the reason, never waited for.
    """
    from .agents_restart import RestartOutcome

    for pane in dict.fromkeys(panes):
        try:
            detail = _restart_other(pane, setup, dry_run)
        except (Unfinished, pane_driver.HerdrUnavailable) as exc:
            report_failure("agents-restart-handoff", str(exc))
            yield RestartOutcome(pane, "claude", "failed", str(exc))
        except RestartError as exc:
            yield RestartOutcome(pane, "", "skipped", str(exc))
        except Exception as exc:  # noqa: BLE001  # 一格出錯不能讓後面的不做、前面的結果看不到
            report_failure("agents-restart-handoff", f"窗格 {pane}:{type(exc).__name__}: {exc}")
            yield RestartOutcome(pane, "claude", "failed", f"未預期的錯誤({type(exc).__name__}: {exc})")
        else:
            yield RestartOutcome(pane, "claude", "dry_run" if dry_run else "restarted", detail)


def _restart_other(pane: str, setup: Setup, dry_run: bool) -> str:
    session, thread, label = _ready(pane, redraw=not dry_run)
    then = f",換成{setup}" if setup else ""
    if dry_run:
        return f"將清空{then},再接手「{label}」"
    pane_driver.claim_schedule(pane)
    try:
        restart(pane, session, thread, setup, author=session)
    finally:
        pane_driver.release_schedule(pane)
    return f"已清空{then},並送出接手「{label}」"


def _idle_now(pane: str) -> dict:
    from .agents_restart import _check_quiet_idle

    agent, reason = _check_quiet_idle(pane, wait_for_idle=False)
    if agent is None:
        raise RestartError(reason)
    return agent


def _ready(pane: str, *, redraw: bool) -> tuple[str, str, str]:
    """(conversation, thread to pick up, label) of a pane that can be cleared now; raises why not."""
    if pane == pane_driver.self_pane():
        raise RestartError("這是目前所在的窗格;請改用 acg memory handoff restart")
    agent = _idle_now(pane)
    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind is None or kind != pane_agents.CLAUDE:
        raise RestartError(f"只支援 Claude 窗格,這格是 {agent.get('agent') or '未知'}")
    if blocked := pane_driver.box_problem(*pane_driver.read_box(pane, kind.name, redraw=redraw)):
        raise RestartError(blocked)
    session = _session(agent, pane)
    if not session:
        raise RestartError("讀不到這格現在是哪一段對話")
    notes = _require_latest(pane, session)
    label = "、".join(note.thread for note in notes)
    return session, notes[0].thread if len(notes) == 1 else "", label


def _require_latest(pane: str, session: str) -> "list[Handoff]":
    """The handoffs this conversation left, once nothing in it is newer than any of them."""
    if pane_driver.background_shells_shown(pane):
        raise RestartError("還有背景工作在跑")
    notes = left_by(session)
    if not notes:
        raise RestartError("這段對話沒有寫交接;先請它交接")
    for note in notes:
        try:
            # 交接的時間只記到秒,實際寫入最晚在那一秒的尾巴
            written = datetime.fromisoformat(note.updated) + timedelta(seconds=1)
            moved = transcripts.moved_on_since(session, written)
        except (TypeError, ValueError):
            moved = None
        if moved is None:
            raise RestartError(f"無法確認交接「{note.thread}」是不是最新的(讀不到時間或對話紀錄)")
        if moved:
            raise RestartError(
                f"交接「{note.thread}」寫好之後({note.updated})這段對話還有新的進度;請它更新交接再試"
            )
    if len(notes) > 1 and {note.session_name for note in notes} != {_session_name(session) or None}:
        # 不帶線名的接手是用 session 名稱認線的:改過名就接不回來,還可能接到別人的
        raise RestartError("這段對話留了多條線,但線上記的 session 名稱跟現在不同;請到那格自己接手")
    return notes


def _session_name(session: str) -> str:
    """What the running Claude that holds this conversation is called now."""
    for path in (paths.CLAUDE_HOME / "sessions").glob("*.json"):
        record = pane_agents.claude_session_record(int(path.stem)) if path.stem.isdigit() else {}
        if str(record.get("sessionId") or "").lower() == session.lower():
            return str(record.get("name") or "").strip()
    return ""
