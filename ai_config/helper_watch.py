"""Close one-shot helpers once their work is in, and remember how to get them back.

A helper spawned for one job keeps its agent and MCP servers in memory until
someone closes it (about 0.6 GB for an idle Antigravity). One background
process per herdr looks after all of them and ends with the last one: a
helper that reported to its lead and then stayed idle is closed; one that
stopped without reporting, or has something worth keeping, is only pointed
out to its lead, once per task.

An idle Codex or Antigravity pane beside a Claude session that acg did not
open (or opened before 1.0.193) is taken in too, on a much longer clock: the
Claude session is told first, and only a pane it was told about is closed.

What a helper was asked and what it reported are separate stamp files next
to its ownership record, so the processes writing them never rewrite each
other's.
"""

import contextlib
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import agent_helpers as helpers
from . import pane_agents, pane_driver
from .locking import exclusive_lock
from .memory_paths import _write_text_atomic, assert_plain_path
from .subproc import UTF8, background, no_window

COMMAND = "__helpers-watch"
CLOSE_AFTER = 600.0
# 停下來卻沒回報,多等一會兒再問:它可能只是兩輪之間的空檔
ASK_AFTER = 300.0
BLOCKED_AFTER = 60.0
# 不是 spawn 開的窗格可能是使用者自己在用:先說,再等很久。兩段加起來要短於 LIFETIME,換手時才不會一直重算
IDLE_TELL_AFTER = 3600.0
IDLE_CLOSE_AFTER = 8 * 3600.0
POLL_SECONDS = 30.0
# herdr 這麼久沒回應就收工;一支也不跑超過半天,更新後才會換成新版
GIVE_UP_AFTER = 1800.0
LIFETIME = 12 * 3600.0
CLOSED_KEPT = 30
_AGY_QUOTA = re.compile(r"individual quota reached|RESOURCE_EXHAUSTED", re.IGNORECASE)
_UNREADABLE = "?"
_MOVED_ON = "回報之後又有新的進度"
# 記錄回報是附帶的:出錯不能讓訊息送不出去
_HARMLESS = (OSError, RuntimeError, ValueError, pane_driver.PaneError)


# ─── what is on record ────────────────────────────────────────


def _socket_key() -> str:
    socket = pane_driver.socket()
    return os.path.normcase(os.path.abspath(socket)) if socket else ""


def new_record(pane: str, lead: dict, kind: str, cwd: Path, title: str, *, keep: bool) -> dict:
    """The fields a helper's ownership record needs to be looked after; `lead` is the lead's pane."""
    return {
        "pane": pane, "lead": helpers._field(lead, "pane_id"),
        "lead_terminal": str(lead.get("terminal_id") or ""), "lead_name": helpers._pane_agent_name(lead),
        "kind": kind, "cwd": str(cwd), "title": title, "keep": keep,
        "socket": _socket_key(), "changes": _changes(cwd),
    }


def _load(path: Path) -> dict:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _one_shot(record: dict) -> bool:
    """Records from before 1.0.193 name no lead: nobody was told those would close."""
    return record.get("keep") is False and all(
        isinstance(record.get(field), str)
        for field in ("terminal_id", "pane", "lead", "lead_terminal", "kind", "cwd", "socket")
    )


def _adopted(record: dict) -> bool:
    """A pane acg took in. `keep` is None, not False: a watcher from before 1.0.206 would close it in ten minutes."""
    return record.get("adopted") is True and _one_shot({**record, "keep": record.get("keep") is not None})


def _watched(socket: str) -> dict[Path, dict]:
    return {
        path: record for path in (helpers.state_dir() / "agent-helpers").glob("*.json")
        if (_one_shot(record := _load(path)) or _adopted(record)) and record["socket"] == socket
    }


def _stamp(path: Path, what: str) -> dict:
    stamp = _load(path.with_suffix(f".{what}"))
    return stamp if isinstance(stamp.get("order"), int) else {"order": 0}


def _mark(path: Path, what: str, **details: object) -> None:
    # 先後用遞增的編號記,不用時鐘:時間可能往回調,休眠醒來也會往前跳
    order = max(_stamp(path, kind)["order"] for kind in ("asked", "reported")) + 1
    _write_text_atomic(path.with_suffix(f".{what}"), json.dumps({"order": order, **details}) + "\n")


def forget(path: Path) -> None:
    """Drop a helper's record and stamps."""
    for stamp in path.parent.glob(f"{path.stem}.*"):
        stamp.unlink(missing_ok=True)


def _helper(pane: str) -> "tuple[Path, dict]":
    """This pane's record if it still is the one-shot helper the record is about."""
    path = helpers._state_path(pane)
    record = _load(path)
    if not _one_shot(record) or not helpers._owner(helpers._pane(pane))[1]:
        return path, {}
    return path, record


# ─── messages between a lead and its helpers ──────────────────


def _any_helpers() -> bool:
    return any((helpers.state_dir() / "agent-helpers").glob("*.json"))


def _reporting(sender: str, target: str) -> "tuple[Path, dict, bool]":
    """(record path, record, sure) of the helper that is writing to its lead; an empty record if none.

    Codex runs its tools under a shared daemon, so its pane is a guess unless
    the rollout that pane has open is the thread that is asking.
    """
    if not sender or not target:
        return Path(), {}, False
    path, record = _helper(sender)
    if not record or record["lead"] != target:
        return path, {}, False
    thread = pane_agents.codex_env_session()
    if not thread:
        return path, record, True
    pid = pane_agents.pane_pid(sender, pane_agents.CODEX)
    found = helpers.codex_archive.pane_rollout(pid, helpers._pane(sender).get("cwd"), "") if pid else None
    return path, record, bool(found) and found[0].thread == thread.lower()


def footer(sender: str, target: str) -> str:
    """What a one-shot helper's report should tell its lead about the helper itself."""
    if not _any_helpers():
        return ""
    with contextlib.suppress(*_HARMLESS):
        _, record, sure = _reporting(sender, target)
        if record and sure:
            return (
                f"(一次性小弟 {sender}:回報後閒置 {int(CLOSE_AFTER // 60)} 分鐘會自動關閉。"
                f"要追問就直接回覆;要留著:acg agents keep {sender})"
            )
    return ""


def unreported(sender: str, target: str) -> str:
    """What to tell a one-shot helper that just asked its lead something with --wait.

    Agents add --wait to a report on their own; it counts as a question, so
    without a word the pane would stay open and its lead be told that nothing
    was reported (Windows, 2026-12-23).
    """
    if _any_helpers():
        with contextlib.suppress(*_HARMLESS):
            _, record, _ = _reporting(sender, target)
            if record:
                return (
                    "這則帶了 --wait,算提問、不算回報;"
                    f'工作做完時請再執行 acg msg send {target} "<結果>"(不加 --wait)'
                )
    return ""


def note_asked(target: str) -> None:
    """Something is about to be sent to this pane: if it is a helper, its last report is no longer the last word."""
    if target and _any_helpers():
        with contextlib.suppress(*_HARMLESS):
            path, record = _helper(target)
            if record:
                _mark(path, "asked")


def note_reported(sender: str, target: str) -> None:
    """A helper's message reached its lead."""
    if _any_helpers():
        with contextlib.suppress(*_HARMLESS):
            path, record, sure = _reporting(sender, target)
            if record:
                _mark(path, "reported", seq=_seq(pane_driver.agent(sender)) if sure else None)


def note_answered(target: str) -> None:
    """Somebody waited for this helper's answer and got it, which is as good as a report."""
    if target and _any_helpers():
        with contextlib.suppress(*_HARMLESS):
            path, record = _helper(target)
            if record:
                _mark(path, "reported", seq=_seq(pane_driver.agent(target)))


def _seq(agent: "dict | None") -> "int | None":
    """The number of this agent's last status change, from a count all of herdr shares."""
    value = (agent or {}).get("state_change_seq")
    return value if type(value) is int else None


# ─── looking after them ───────────────────────────────────────


def _lock_name(socket: str) -> str:
    return f".ai-config-helpers-{hashlib.sha256(socket.encode()).hexdigest()[:12]}.lock"


def _agent_name(pane: dict) -> str:
    """The pane's herdr agent name, given one if it has none: herdr restarts change terminal_id but keep this."""
    name = helpers._pane_agent_name(pane)
    if not name:
        name = helpers._managed_agent_name(helpers._field(pane, "terminal_id"))
        helpers._result("agent", "rename", helpers._field(pane, "pane_id"), name)
    return name


def _unclaimed(caller: str, session: str) -> "tuple[dict, list[dict]]":
    """This Claude pane, and the Codex and Antigravity panes in its tab that it should take in."""
    panes = helpers._panes() if caller else []
    lead = next((pane for pane in panes if pane.get("pane_id") == caller and pane.get("agent") == "claude"), None)
    # 小弟自己也是 Claude 時不收:它一回報就會關,之後沒有人收得到通知
    if lead is None or helpers._owner(lead)[1]:
        return {}, []
    return lead, [
        pane for pane in panes
        if pane.get("tab_id") == lead.get("tab_id") and pane.get("agent") in ("codex", "agy")
        and (_wanted(owner := helpers._owner(pane)[1], caller, session) or _renamed(pane, owner))
    ]


def _wanted(owner: dict, caller: str, session: str) -> bool:
    if owner.get("keep") is True or _one_shot(owner):
        return False
    if not _adopted(owner):
        return True
    if owner["lead"] == caller and session and owner.get("lead_session") != session:
        # 同一格 /clear 或重開過:新的對話沒看過之前的通知
        return True
    return _lead(owner) is None


def _renamed(pane: dict, owner: dict) -> bool:
    """Named after it was taken in; without the new name a herdr restart would lose the record, `keep` included."""
    return bool(owner.get("adopted")) and helpers._pane_agent_name(pane) not in ("", owner.get("agent_name"))


def adopt(caller: str, session: str = "") -> None:
    """Take in the Codex and Antigravity panes in this Claude session's tab that nobody looks after.

    2026-12-29: four of them had been idle for five days. They were opened by
    hand or by an older acg, so the watcher skipped them and only
    `agents tidy` ever named them.
    """
    lead, found = _unclaimed(caller, session)
    for pane in found:
        with contextlib.suppress(*_HARMLESS):
            _take_in(pane, lead, session)


def _take_in(pane: dict, lead: dict, session: str) -> None:
    kind, name = str(pane["agent"]), helpers._field(pane, "pane_id")
    before = _load(helpers._state_path(name))
    path, owner = helpers._owner(pane)
    if _wanted(owner, helpers._field(lead, "pane_id"), session):
        # agent 可能不在窗格當初打開的目錄:沒提交的修改和接回都要看它實際在的那個
        cwd = Path(pane_agents.pane_cwd(pane))
        label = str(pane.get("label") or "").strip()
        if not label:
            # 沒名字的窗格,老大和使用者都看不出是誰、在做什麼
            label = helpers._label(helpers._helper_name(helpers._panes()), kind, helpers._task_title(cwd.name))
            helpers._result("pane", "rename", name, label)
        title = label.replace("（", "：").replace("）", "")
        record = new_record(name, lead, kind, cwd, title, keep=False)
        record.update(
            terminal_id=helpers._field(pane, "terminal_id"), name=label.partition("（")[0],
            agent_name=_agent_name(pane), adopted=True, keep=None, lead_session=session,
        )
        if _adopted(owner):
            record["changes"] = owner.get("changes", record["changes"])
    else:
        record = {**owner, "agent_name": helpers._pane_agent_name(pane)}
    # git 和 herdr 可能花上好幾秒,都在鎖外做完;這段時間有人說要留,就以他說的為準
    with pane_driver.pane_lock(name):
        if _load(path) != before:
            return
        if record.get("lead_session") != owner.get("lead_session") or record.get("lead") != owner.get("lead"):
            # 新接手的 Claude 還沒被通知過
            forget(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_text_atomic(path, json.dumps(record) + "\n")


def ensure_running(session: str = "") -> None:
    """Start the background process when there are panes to look after and it is not there.

    With the pane's own Claude `session`, also when there are panes to take in.
    """
    socket = _socket_key()
    if not socket:
        return
    caller = os.environ.get("HERDR_PANE_ID", "").strip()
    with contextlib.suppress(*_HARMLESS):
        if session and _unclaimed(caller, session)[1]:
            # 收編要跑 git,大的 repo 會拖過開場 hook 的 10 秒:交給背景
            _start(socket, caller, session)
            return
    if not _any_helpers() or not _watched(socket):
        return
    with exclusive_lock(_lock_name(socket)) as free:
        pass
    if free:
        _start(socket)


def _start(socket: str, *lead: str) -> None:
    """The installed acg, not this one: after an update this process may run a version that is gone."""
    from .paths import scheduled_command

    subprocess.Popen(
        [*scheduled_command(), COMMAND, *lead], cwd=os.path.expanduser("~"),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={**os.environ, "HERDR_SOCKET_PATH": socket, "PYINSTALLER_RESET_ENVIRONMENT": "1"}, **background(),
    )


def run_detached(args: list[str]) -> int:
    socket = _socket_key()
    if not socket:
        return 0
    if args:
        with contextlib.suppress(*_HARMLESS):
            adopt(*args[:2])
    started = answered = time.monotonic()
    seen: dict[tuple, dict] = {}
    refused = 0
    while _watched(socket):
        with exclusive_lock(_lock_name(socket)) as acquired:
            if not acquired:
                # 可能只是別的 acg 正在探這把鎖,不是真的有一支在跑
                refused += 1
                if refused > 3:
                    return 0
                time.sleep(1)
                continue
            while records := _watched(socket):
                now = time.monotonic()
                if _round(records, seen):
                    answered = now
                elif now - answered > GIVE_UP_AFTER:
                    return 0   # herdr 關了:下次在 herdr 裡開 session 會再啟動
                if now - started > LIFETIME:
                    break
                time.sleep(POLL_SECONDS)
        if time.monotonic() - started > LIFETIME:
            # 換成現在裝的那一版接手;Windows 也才刪得掉舊版目錄
            _start(socket)
            return 0
        # 放開鎖的瞬間可能剛好有新的小弟登記,而它看到鎖還在就沒有另開一支:回頭再看一次
    return 0


def _round(records: dict[Path, dict], seen: dict[tuple, dict]) -> bool:
    """Look at every helper once; False when herdr did not answer."""
    try:
        panes = {pane.get("pane_id"): pane for pane in helpers._panes()}
    except pane_driver.PaneError:
        return False
    for path, record in records.items():
        mine = seen.setdefault((path, record["terminal_id"]), {})
        current = panes.get(record["pane"])
        if current is None:
            forget(path)
            continue
        try:
            _look(path, record, current, mine)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, pane_driver.PaneError) as exc:
            from .shared_hooks import _log

            if mine.get("error") != str(exc):
                mine["error"] = str(exc)
                _log(COMMAND, f"窗格 {record['pane']}:{exc}")
    return True


def _look(path: Path, record: dict, current: dict, mine: dict) -> None:
    pane, now = record["pane"], time.monotonic()
    if not helpers._owner(current)[1]:
        # 編號給了別的窗格就不再是它。herdr 剛重開時名稱會晚一點才恢復,先等一段時間
        if now - mine.setdefault("stranger", now) >= CLOSE_AFTER:
            forget(path)
        return
    mine.pop("stranger", None)
    agent = pane_driver.agent(pane)
    status = str(agent.get("agent_status") or "") if agent else "gone"
    seq = _seq(agent)
    if status == "working" or mine.get("seq") != seq:
        mine.update(seq=seq, quiet=now)
    asked, reported = _stamp(path, "asked")["order"], _stamp(path, "reported")
    done = reported["order"] > asked
    unsettled = _settle(path, reported, status, seq) if done and agent else ""
    if status == "working":
        return
    quiet = now - mine.setdefault("quiet", now)
    if record.get("adopted"):
        if status == "gone":
            if quiet >= ASK_AFTER:
                forget(path)   # 之後在這格再開 agent,下次還收得進來
        else:
            _look_adopted(path, record, status, seq, mine)
        return
    if status == "gone":
        # 只剩 shell,不佔多少記憶體,使用者可能正在裡面做別的事:不關,也不用再看
        if quiet >= ASK_AFTER:
            if not done:
                _tell(path, record, "gone", asked, "裡面的 agent 已經結束,沒有回報")
            _set_keep(path)
        return
    if status == "blocked":
        if quiet >= BLOCKED_AFTER:
            _tell(path, record, "blocked", asked, "停在確認或問題畫面,要到那格處理")
        return
    if not done:
        if quiet >= ASK_AFTER:
            _tell(path, record, "stopped", asked, _why_stopped(pane))
        return
    if quiet < CLOSE_AFTER:
        return
    if reason := unsettled or _worth_keeping(pane, record):
        _tell(path, record, "kept", asked, f"已經回報,但{reason},所以沒有自動關閉")
        # 草稿剛清掉、剛提交完不能馬上關:重新算一段,這段時間也不去重畫或跑 git
        mine["quiet"] = now
        return
    helpers.close(pane, unless=lambda: _changed_since(path, record, reported) or _worth_keeping(pane, record))


def _look_adopted(path: Path, record: dict, status: str, seq: "int | None", mine: dict) -> None:
    """Point out an idle pane acg did not open; close it only a long idle stretch after its lead was told."""
    pane, now = record["pane"], time.monotonic()
    # 沒有流水號就分不出後來有沒有人用過;停在問題畫面的也不關
    if seq is None or status not in pane_driver.STOPPED or now - mine["quiet"] < IDLE_TELL_AFTER:
        return
    told = _stamp(path, "told-idle")
    if not told["order"] or told.get("task") != seq:
        _tell(
            path, record, "idle", seq,
            f"閒置超過 {int(IDLE_TELL_AFTER // 3600)} 小時了。用不到就關掉;還要用請執行 acg agents keep {pane}。"
            f"都沒做的話,再閒置 {int(IDLE_CLOSE_AFTER // 3600)} 小時、對話又接得回來的會自動關閉",
        )
        mine["told"] = now
        return
    # 從通知送到的那一刻起算,不是從開始閒置:通知可能晚了一整夜才送得出去。重新啟動後不知道何時送的,重新起算
    if now - mine.setdefault("told", now) < IDLE_CLOSE_AFTER:
        return

    def reason() -> str:
        if _load(path) != record:
            return "已改成保留"
        if _seq(pane_driver.agent(pane)) != seq:
            return "剛剛又有人用了"
        if _lead(record) is None:
            # 通知過的那個 Claude 不在了,沒有人能再說要留:等下一個接手的重新通知
            return "收到通知的 Claude 已經不在"
        return _worth_keeping(pane, record)

    why = reason() or helpers.close(pane, unless=reason, only_if_reopens=True)
    if any(row.get("pane_id") == pane for row in helpers._panes()):
        _tell(path, record, "kept", seq, f"一直閒置,但沒有自動關閉({why})")
        # 草稿剛清掉、剛提交完不能馬上關:重新等一段
        mine["told"] = now


def _settle(path: Path, reported: dict, status: str, seq: "int | None") -> str:
    """Why the report is not the last thing this helper did; '' while it still is.

    herdr gives every status change the next number of one shared count. The
    turn that reported keeps its number until it ends, and the pane then keeps
    the number it ended with. Any other change is a new turn, whoever started
    it, except done becoming idle, which only means somebody looked. Kept on
    disk: a restarted watcher must not forget a turn it saw.
    """
    if type(reported.get("seq")) is not int or seq is None:
        return "確認不了回報之後有沒有新的進度"
    settled = _stamp(path, "settled")
    if settled.get("task") != reported["order"]:
        settled = {}
    if settled.get("moved"):
        return _MOVED_ON
    now = {"task": reported["order"], "seq": seq, "status": status}
    if status == "working":
        moved = bool(settled) or seq != reported["seq"]
    else:
        moved = bool(settled) and seq != settled["seq"] and (settled["status"], status) != ("done", "idle")
        if not moved and (settled.get("seq"), settled.get("status")) != (seq, status):
            _mark(path, "settled", **now)
    if moved:
        _mark(path, "settled", **now, moved=True)
        return _MOVED_ON
    return ""


def _why_stopped(pane: str) -> str:
    shown = helpers._screen(pane, recent=True)[-4000:]
    if helpers._QUOTA_MESSAGE.search(shown) or _AGY_QUOTA.search(shown):
        return "額度用完停住了,沒有回報;由你決定改派別人、等額度恢復,或關掉"
    return "停下來了,但沒有用 acg msg 回報;請到那格看結果,或請它回報"


def _changed_since(path: Path, record: dict, reported: dict) -> str:
    """Asked again, reported again or told to stay while the close was being decided."""
    if _load(path) != record:
        return "已改成保留"
    if _stamp(path, "reported") != reported or _stamp(path, "asked")["order"] > reported["order"]:
        return "剛收到新的訊息"
    agent = pane_driver.agent(record["pane"])
    return _settle(path, reported, str((agent or {}).get("agent_status") or ""), _seq(agent))


def _worth_keeping(pane: str, record: dict) -> str:
    agent = pane_driver.agent(pane)
    if agent is None or agent.get("agent") != record["kind"]:
        return "裡面已經不是原本的 agent"
    if agent.get("agent_status") not in pane_driver.STOPPED:
        return "它又開始忙了"
    if blocked := pane_driver.box_problem(*pane_driver.read_box(pane, record["kind"])):
        return blocked
    if record["kind"] == "claude" and pane_driver.background_work_shown(pane):
        return "還有背景指令在跑"
    changes = _changes(Path(record["cwd"]))
    if changes == _UNREADABLE:
        return "讀不到工作目錄的 git 狀態"
    if changes and changes != record.get("changes"):
        return "工作目錄有還沒提交的修改"
    return ""


def _changes(cwd: Path) -> str:
    """A fingerprint of the uncommitted changes below `cwd`; '' for none or no git repository."""
    if not cwd.is_dir():
        return ""
    try:
        done = subprocess.run(
            ["git", "-C", str(cwd), "status", "--porcelain=v1", "-z"], capture_output=True, text=True, **UTF8,
            stdin=subprocess.DEVNULL, timeout=20, check=False, creationflags=no_window(),
            # 只是看一眼:不要為了更新索引去搶別人正在用的鎖
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return _UNREADABLE
    if done.returncode != 0:
        return "" if "not a git repository" in done.stderr else _UNREADABLE
    return hashlib.sha256(done.stdout.encode("utf-8", "surrogateescape")).hexdigest() if done.stdout else ""


def _lead(record: dict) -> "dict | None":
    """The agent that recruited this helper, if it is still the one in that pane."""
    try:
        pane = helpers._pane(record["lead"])
    except pane_driver.HerdrUnavailable:
        raise
    except pane_driver.PaneError:
        return None
    name = record.get("lead_name")
    if pane.get("terminal_id") != record["lead_terminal"] and not (name and helpers._pane_agent_name(pane) == name):
        return None
    agent = pane_driver.agent(record["lead"])
    if record.get("adopted") and (agent or {}).get("agent") != "claude":
        # 同一格退出 Claude 改開 Codex:終端沒變,但收到通知的那個已經不在
        return None
    return agent


def _tell(path: Path, record: dict, what: str, asked: int, message: str) -> None:
    """Tell the lead once per task; a lead that cannot take a message now is tried again."""
    told = _stamp(path, f"told-{what}")
    if told["order"] and told.get("task") == asked:
        return
    from . import messaging

    lead = _lead(record)
    if lead is None:
        return
    pane = record["pane"]
    with contextlib.suppress(messaging.MessagingError):
        messaging.send_herdr_notice(
            record["lead"], str(lead.get("agent") or ""),
            f"小弟 {pane}（{record.get('title') or record['kind']}）{message}。"
            f"看完可以用 acg agents close {pane} 關掉,之後要接回來用 acg agents reopen。",
            allow_working=True,
        )
        _mark(path, f"told-{what}", task=asked)


def strangers() -> list[str]:
    """Idle Codex and Antigravity panes nobody looks after, such as one with no Claude in its tab."""
    lines = []
    for pane in helpers._panes():
        if pane.get("agent") not in ("codex", "agy") or pane.get("agent_status") not in pane_driver.STOPPED:
            continue
        owner = helpers._owner(pane)[1]
        # 收進來之後那個 Claude 關掉了,一樣沒有人看管
        if not owner or (_adopted(owner) and _lead(owner) is None):
            label = pane.get("label") or pane.get("agent")
            lines.append(f"{pane.get('pane_id')}  {label}  {pane.get('cwd') or ''}")
    return lines


# ─── keeping and getting back ─────────────────────────────────


def _set_keep(path: Path) -> None:
    if record := _load(path):
        _write_text_atomic(path, json.dumps({**record, "keep": True}) + "\n")


def keep(pane: str) -> str:
    """Never close this helper on its own."""
    # 跟自動關閉搶同一把鎖:說了會留著就一定留著
    with pane_driver.pane_lock(pane):
        current = helpers._pane(pane)
        path, owner = helpers._owner(current)
        if owner:
            _set_keep(path)
        elif current.get("agent") in ("codex", "agy"):
            # 還沒收進來的先記下要留,之後才不會被收走
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_text_atomic(path, json.dumps({
                "terminal_id": helpers._field(current, "terminal_id"), "agent_name": _agent_name(current),
                "adopted": True, "keep": True,
            }) + "\n")
        else:
            raise helpers.HelperError(f"窗格 {pane} 裡不是 Codex 或 Antigravity 小弟,本來就不會自動關閉")
    return f"{pane} 會留著,做完不會自動關閉;要關用 acg agents close {pane}"


def _closed_path() -> Path:
    return helpers.state_dir() / "agent-helpers-closed.json"


def _closed() -> list[dict]:
    assert_plain_path(_closed_path(), directory=False)
    try:
        rows = json.loads(_closed_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [
        row for row in rows if isinstance(row, dict)
        and all(isinstance(row.get(field), str) and row[field] for field in ("kind", "session", "cwd"))
    ] if isinstance(rows, list) else []


def describe(current: dict, owner: dict, pid: "int | None", rollout: "tuple | None") -> dict:
    """What reopening this pane's conversation takes; {} when it cannot be named for sure. Read before closing.

    For Codex only the rollout its process has open counts: herdr's id can be another pane's.
    """
    kind = pane_agents.get_kind(str(current.get("agent") or ""))
    row = {"label": str(current.get("label") or "")}
    if kind is not None and kind == pane_agents.CODEX:
        if rollout is None:
            return {}
        found, env = rollout
        return {
            **row, "kind": "codex", "session": found.thread, "cwd": str(found.cwd),
            "env": {**env, "CODEX_HOME": str(found.home)},
        }
    agent = pane_driver.agent(helpers._field(current, "pane_id"))
    session = pane_driver.current_session(current["pane_id"], agent, kind, pid) if agent and kind else ""
    cwd = str(owner.get("cwd") or current.get("cwd") or "")
    env = pane_agents.account_env(kind, pid) if kind else {}
    return {**row, "kind": kind.name, "session": session, "cwd": cwd, "env": env} if kind and session and cwd else {}


def remember(row: dict) -> None:
    """Keep a closed helper's conversation on the list `reopen` offers."""
    for _ in range(50):
        with exclusive_lock(".ai-config-helpers-closed.lock") as acquired:
            if acquired:
                rows = [old for old in _closed() if old["session"] != row["session"]]
                _closed_path().parent.mkdir(parents=True, exist_ok=True)
                kept = [{**row, "closed": time.time()}, *rows][:CLOSED_KEPT]
                _write_text_atomic(_closed_path(), json.dumps(kept, ensure_ascii=False, indent=2) + "\n")
                return
        time.sleep(0.1)
    raise helpers.HelperError(f"記不下關掉的對話 {row['session']}:另一個 acg 正在寫")


def reopen(session: str = "") -> str:
    """List closed helpers, or bring one conversation back in a new pane that stays."""
    rows = _closed()
    if not session:
        if not rows:
            return "沒有關掉過的小弟"
        return "\n".join(["關掉的小弟(新的在前),用 acg agents reopen <id 開頭> 接回:", *(
            f"  {row['session']}  {time.strftime('%m-%d %H:%M', time.localtime(row.get('closed') or 0))}"
            f"  {row.get('label') or row['kind']}  {row['cwd']}"
            for row in rows
        )])
    matching = [row for row in rows if row["session"].startswith(session)]
    if len(matching) != 1:
        raise helpers.HelperError(f"{'找不到' if not matching else '有好幾個'}以 {session} 開頭的對話")
    row = matching[0]
    cwd = Path(row["cwd"])
    if not cwd.is_dir():
        raise helpers.HelperError(f"原本的工作目錄已經不在:{cwd}")
    kind = pane_agents.get_kind(row["kind"])
    if kind is None:
        raise helpers.HelperError(f"不認得 {row['kind']}")
    saved = row.get("env")
    env = {
        key: saved[key] for key in (("HOME",) if kind == pane_agents.AGY else ("CODEX_HOME", "CODEX_SQLITE_HOME"))
        if isinstance(saved.get(key), str)
    } if isinstance(saved, dict) else {}
    from .agents_restart import _resume_command, check_agy_account

    if kind == pane_agents.AGY and env:
        check_agy_account(env.get("HOME", ""))
    # 會改到 Codex 狀態的解封放最後:id 不對、不在 herdr 裡都要先被擋下
    pane = helpers.open_pane(
        kind.name, cwd, str(row.get("label") or f"接回的 {kind.name}"),
        _resume_command(kind, row["session"], env, ""),
        before=(lambda: _unarchive(row["session"], env)) if kind == pane_agents.CODEX else None,
    )
    return f"已在 {pane} 接回 {row.get('label') or row['session']};它會留著,要關用 acg agents close {pane}"


def _unarchive(session: str, env: dict) -> None:
    """Closing a Codex helper archives its thread, and an archived one cannot be resumed."""
    from .claude_plugin import codex_binary

    binary = codex_binary()
    if binary is None:
        raise helpers.HelperError("找不到 Codex 執行檔")
    # 沒封存過的會失敗,那正好不用做;真的接不回來,窗格裡看得到 Codex 的說明
    inherited = {
        key: value for key, value in os.environ.items()
        if key not in ("CODEX_HOME", "CODEX_SQLITE_HOME", "CODEX_EXEC_SERVER_URL")
    }
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [os.path.abspath(binary), "--no-daemon", "unarchive", session], env={**inherited, **env},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False, creationflags=no_window(),
        )
