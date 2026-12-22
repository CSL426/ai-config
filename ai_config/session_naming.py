"""Naming the long-running Claude sessions, and keeping herdr's pane name in step.

A project usually has at least one session that runs for days; that one is
a colleague, worth a name. A one-off task or a subagent is not. Handoffs tie
a thread to the session's name, and herdr shows the pane's name, so the two
should agree. Claude Code has no setting or hook output that names a
session: it takes `/rename <name>` typed in, which herdr can do for a
session in its pane once the turn is over.
"""

import json
import os
import re
import sys
from pathlib import Path

from . import pane_agents
from .paths import CLAUDE_HOME

# 第一則就提醒:這個專案還沒有取名的長期 session;已經有的話,聊到第幾則還沒取名再提醒
NUDGE_WHEN_FIRST = 1
NUDGE_WHEN_OTHERS = 10
MAX_NAME = 40
HERDR_NAME_MAX = 32
_NAME = re.compile(r"^[^\s/\\\x00-\x1f-][^\x00-\x1f]*$")


def _records() -> list:
    """(pid, record) for each Claude session record whose process is alive."""
    root = CLAUDE_HOME / "sessions"
    found = []
    for path in root.glob("*.json") if root.is_dir() else []:
        try:
            pid = int(path.stem)
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and _alive(pid):
            found.append((pid, record))
    return found


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        return True  # 記錄檔在 Windows 上由 Claude Code 自己清;判斷不了就當它還在
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def record_of(session_id: str) -> dict:
    for _pid, record in _records():
        if record.get("sessionId") == session_id:
            return record
    return {}


def chosen_name(record: dict) -> str:
    """The name someone gave the session; "" for none or Claude Code's default.

    An unnamed session gets a display name from its directory and a short
    suffix (ai-config-46): that is not a name anyone chose.
    """
    name = str(record.get("name") or "").strip()
    folder = Path(str(record.get("cwd") or "")).name
    if not name or (folder and re.fullmatch(rf"{re.escape(folder)}-[0-9a-f]{{1,6}}", name)):
        return ""
    return name


def _named_elsewhere(record: dict) -> bool:
    """Another live, named, interactive session in the same project."""
    return any(
        other.get("sessionId") != record.get("sessionId")
        and other.get("cwd") == record.get("cwd")
        and chosen_name(other)
        and other.get("kind", "interactive") == "interactive"
        for _pid, other in _records()
    )


def _count_path(session_id: str) -> Path:
    from .autoupdate import state_dir

    return state_dir() / "session-prompts" / f"{re.sub(r'[^A-Za-z0-9-]', '_', session_id)}.count"


def _prompt_number(session_id: str) -> int:
    path = _count_path(session_id)
    try:
        seen = int(path.read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        seen = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(seen + 1), encoding="utf-8")
    return seen + 1


def nudge(value: dict) -> str:
    """What to tell an unnamed long-running session, once or twice; "" otherwise."""
    if value.get("hook_event_name") != "UserPromptSubmit":
        return ""
    session_id = str(value.get("session_id") or "")
    record = record_of(session_id) if session_id else {}
    if not record or record.get("kind", "interactive") != "interactive":
        return ""
    if record.get("entrypoint", "cli") != "cli" or chosen_name(record):
        return ""
    others = _named_elsewhere(record)
    number = _prompt_number(session_id)
    if number != (NUDGE_WHEN_OTHERS if others else NUDGE_WHEN_FIRST):
        return ""
    project = Path(str(record.get("cwd") or ".")).name
    how = "acg memory handoff name <名稱>"
    if others:
        return (
            f"acg:這個 session 還沒有名字,{project} 已經有取了名的長期 session。這個若也會持續好幾天"
            f"(不是一次性的小任務或測試),用 `{how}` 取一個工作線名稱;臨時的不用取。"
        )
    return (
        f"acg:這個 session 還沒有名字,{project} 目前也沒有取了名的長期 session,這個很可能就是。"
        f"它若會持續好幾天,用 `{how}` 取名(例如 {project}-main,或照它在做的工作線命名);"
        "只是一次性的小任務、子 agent 或測試就不用取。"
    )


def sync_herdr(value: dict) -> None:
    """Give the herdr pane the session's name when they differ."""
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    session_id = str(value.get("session_id") or "")
    if not pane or not session_id:
        return
    name = chosen_name(record_of(session_id))
    if not name:
        return
    from . import pane_driver

    agent = ((pane_driver.call("agent", "get", pane, timeout=5.0) or {}).get("result") or {}).get("agent")
    if not isinstance(agent, dict) or pane_agents.get_kind(str(agent.get("agent") or "")) is None:
        return
    target = herdr_name(name)
    if not target or agent.get("name") == target:
        return
    if not _renamed(pane_driver.call("agent", "rename", pane, target, timeout=5.0)):
        from .shared_hooks import _log

        _log("session-sync", f"herdr 沒接受窗格 {pane} 的名稱 {target}")


def herdr_name(name: str) -> str:
    """The name as herdr accepts it ([a-z][a-z0-9_-]{0,31}); "" when nothing usable remains.

    Claude keeps the name as chosen (Chinese is fine for /rename); herdr's
    agent names are stricter, so the pane gets a derived one.
    """
    safe = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9_-]", "-", name.lower()))
    return re.sub(r"^[^a-z]+", "", safe)[:HERDR_NAME_MAX].rstrip("-")


def _renamed(answer: "dict | None") -> bool:
    return isinstance(answer, dict) and not answer.get("error")


def valid(name: str) -> str:
    """The name, or "" when it would not work as a session and pane name."""
    name = name.strip()
    if not name or len(name) > MAX_NAME or not _NAME.match(name):
        return ""
    return name


def rename_now(pane: str, session: str, name: str) -> None:
    """The detached half: once the turn ends, type /rename (when supported) and name the pane."""
    from . import handoff_restart as hr
    from . import pane_driver

    hr._wait_stopped(pane, hr.TURN_LIMIT)
    target = herdr_name(name)
    # 確認、打字、改 herdr 名字都在鎖裡,而且用鎖裡重讀的 agent
    with pane_driver.pane_lock(pane):
        agent = pane_driver.agent(pane)
        kind = pane_agents.get_kind(str((agent or {}).get("agent") or ""))
        if agent is None or kind is None:
            raise hr.RestartError(f"窗格 {pane} 裡已經不是要取名的那段對話;沒有改名")
        current, pid = hr.identity(pane, agent, kind)
        if not current or not hr._same(current, session, kind):
            raise hr.RestartError(f"窗格 {pane} 裡已經不是要取名的那段對話;沒有改名")
        if kind in (pane_agents.CLAUDE, pane_agents.CODEX):
            pane_driver.type_into_agent(pane, kind, session, f"/rename {name}", pid=pid)
        if target and not _renamed(pane_driver.call("agent", "rename", pane, target, timeout=10.0)):
            raise hr.RestartError(f"對話名稱已改,但 herdr 沒接受窗格 {pane} 的名稱 {target}")
    if not target:
        hr.report_failure(
            COMMAND,
            f"「{name}」沒有 herdr 能用的字元(只收英文小寫、數字、_、-);對話名稱已改,窗格名稱沒動",
            notify=False,
        )


COMMAND = "__session-rename"


def schedule(name: str) -> str:
    """Name this session: through herdr when in a pane; returns the pane, "" outside herdr."""
    from . import handoff_restart as hr
    from . import pane_driver

    codex_thread = pane_agents.codex_env_session()
    pane = pane_driver.self_pane()
    if not pane:
        if codex_thread and os.environ.get("HERDR_PANE_ID", "").strip():
            raise hr.RestartError(
                "無法確認目前 Codex 對話所在的 herdr 窗格(有多個 Codex 共用背景程序),"
                f"沒辦法自動改名;請使用者自己打:/rename {name}"
            )
        return ""
    agent = hr._agent(pane)
    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind is None:
        return ""
    if kind == pane_agents.CODEX:
        # Codex 只認 CODEX_THREAD_ID;herdr 給的值可能是別格的對話。
        # 背景程序要用 /status 確認,沒有 /proc 或找不到窗格行程就不能排
        if not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
            raise hr.RestartError(
                f"這台沒有 /proc,無法確認窗格 {pane} 的 Codex 行程,"
                f"沒辦法自動改名;請使用者自己打:/rename {name}"
            )
        if not codex_thread:
            raise hr.RestartError(
                f"讀不到窗格 {pane} 這段 Codex 對話的 id,"
                f"沒辦法自動改名;請使用者自己打:/rename {name}"
            )
        if pane_agents.pane_pid(pane, pane_agents.CODEX) is None:
            raise hr.RestartError(
                f"找不到窗格 {pane} 的 Codex 行程,"
                f"沒辦法自動改名;請使用者自己打:/rename {name}"
            )
        session = codex_thread.lower()
    else:
        session = hr._session(agent, pane)
        if not session:
            raise hr.RestartError(
                f"herdr 讀不到窗格 {pane} 的 {kind.name} session,"
                f"沒辦法自動改名;請使用者自己打:/rename {name}"
            )
    pane_driver.claim_schedule(pane)
    return pane_driver.spawn_detached([COMMAND, pane, session, name], pane)


def run_detached(args: list[str]) -> int:
    if len(args) != 3 or not valid(args[2]):
        return 1
    from . import handoff_restart as hr
    from . import pane_driver

    try:
        rename_now(*args)
    except hr.RestartError as exc:
        hr.report_failure(COMMAND, str(exc))
        return 1
    finally:
        pane_driver.release_schedule(args[0])
    return 0
