"""When a Codex account runs out mid-turn, carry on in the same conversation on another one.

Codex fires `PostModelRequest` after every model request, a failed one
included, with the error text; a usage limit ends the turn without a
`Stop`. This hook therefore watches that event. It does no work itself:
it finds the herdr pane and starts a detached process, which waits for the
turn to end, resumes the same conversation under the account with the most
quota left (`agent_helpers.switch_account`, which re-checks that the old
one is spent) and types the continue line. The hook never polls and never
blocks Codex.

Several switches in a short time mean every account is spent or the
quota record is stale: the next one is refused and reported rather than
bouncing between accounts that each fail at once.
"""

import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path

from . import pane_agents, pane_driver

HOOK_COMMAND = "__codex-quota"
COMMAND = "__codex-auto-switch"
CONTINUE_TEXT = "繼續"
# 換帳號後新的一輪又馬上撞到上限:這段時間內第二次就停手回報
REPEAT_WINDOW = 15 * 60
TURN_END_WAIT = 300.0
MAX_INPUT = 1024 * 1024
_LIMIT = re.compile(r"usage limit|hit your (?:usage )?limit", re.IGNORECASE)


def run_hook(args: list[str]) -> int:
    """The PostModelRequest hook: always exit 0, never print; Codex is not held up."""
    with contextlib.suppress(Exception):  # hook 出錯不能影響 Codex
        _run_hook(sys.stdin.read(MAX_INPUT))
    return 0


def _run_hook(raw: str) -> None:
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        return
    nested = payload.get("event")
    event: dict = nested if isinstance(nested, dict) else payload
    name = event.get("hook_event_name") or payload.get("hook_event_name")
    if name != "PostModelRequest" or event.get("status") != "failed":
        return
    if not _LIMIT.search(str(event.get("error") or "")):
        return
    thread = str(payload.get("thread_id") or payload.get("session_id") or "").strip().lower()
    if not thread:
        return
    # Codex 的 hook 跑在共用的背景程序裡,HERDR_PANE_ID 可能是別格的:用對話 id 與它的目錄找,
    # 找到的窗格在背景程序裡還會用 /status 確認是同一段對話
    cwd = payload.get("cwd")
    pane = pane_agents.resolve_codex_pane(
        thread, fallback_pane=os.environ.get("HERDR_PANE_ID", "").strip(),
        cwd=Path(cwd) if isinstance(cwd, str) and Path(cwd).is_absolute() else None,
    )
    if not pane:
        from .handoff_restart import report_failure

        report_failure(COMMAND, f"Codex 對話 {thread} 的額度用完，但找不到它在哪個 herdr 窗格;沒有自動換帳號")
        return
    try:
        pane_driver.claim_schedule(pane)
    except pane_driver.PaneError:
        return  # 這格已經排了一次(同一輪的重試也會觸發),或正在清空接手、重開
    pane_driver.spawn_detached([COMMAND, pane, thread], pane)


def _history_path(pane: str):
    from .autoupdate import state_dir

    return state_dir() / f"codex-auto-switch-{pane_driver.pane_key(pane)}.json"


def _recent_switch(pane: str, now: float) -> bool:
    try:
        last = json.loads(_history_path(pane).read_text(encoding="utf-8")).get("at", 0)
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(last, (int, float)) and 0 <= now - last < REPEAT_WINDOW


def _remember_switch(pane: str, now: float) -> None:
    path = _history_path(pane)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"at": now}), encoding="utf-8")


class Switched(pane_driver.PaneError):
    """The account changed, but carrying on did not: the report must not say it never switched."""


def run_detached(args: list[str]) -> int:
    """The detached half: wait for the turn to end, switch account, continue."""
    from .handoff_restart import report_failure

    if len(args) != 2 or not args[0] or not args[1]:
        return 1
    pane, thread = args
    try:
        message = auto_switch(pane, thread)
    except Switched as exc:
        report_failure(COMMAND, f"窗格 {pane}:{exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - 背景程序沒人看:任何錯都要記下來
        report_failure(COMMAND, f"窗格 {pane} 的 Codex 額度用完，沒有自動換帳號:{exc}")
        return 1
    finally:
        pane_driver.release_schedule(pane)
    pane_driver.notify(message)
    return 0


def auto_switch(pane: str, thread: str) -> str:
    from .agent_helpers import switch_account

    if _recent_switch(pane, time.time()):
        raise pane_driver.PaneError(
            f"{REPEAT_WINDOW // 60} 分鐘內已經自動換過一次帳號，又撞到上限;"
            "可能每個帳號都用完了，或 keepalive 的額度紀錄過期"
        )
    settled, why = pane_driver.wait_settled(pane, pane_agents.CODEX, TURN_END_WAIT)
    if settled is None:
        raise pane_driver.PaneError(f"等不到這一輪結束:{why}")
    pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
    if pid is None:
        raise pane_driver.PaneError("找不到窗格裡的 Codex 行程")
    current = pane_driver.codex_status_session(pane, pid)
    if current.lower() != thread.lower():
        raise pane_driver.PaneError(f"窗格裡的對話是 {current or '未知'},不是撞到上限的 {thread}")
    message = switch_account(pane)
    _remember_switch(pane, time.time())
    try:
        pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
        if pid is None:
            raise pane_driver.PaneError("找不到新的 Codex 行程")
        session = pane_driver.codex_status_session(pane, pid)
        pane_driver.type_into_agent(pane, pane_agents.CODEX, session, CONTINUE_TEXT, pid=pid)
    except Exception as exc:  # 帳號已經換了，要照實說
        raise Switched(f"{message},但沒有輸入「{CONTINUE_TEXT}」:{exc}") from exc
    return f"{message};已輸入「{CONTINUE_TEXT}」接著做"
