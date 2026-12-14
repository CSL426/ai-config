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
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    thread = str(payload.get("thread_id") or payload.get("session_id") or "").strip().lower()
    if thread:
        # Codex 的 hook 跑在共用的背景程序裡,HERDR_PANE_ID 可能是別格的:用對話 id 找
        pane = pane_agents.resolve_codex_pane(thread, fallback_pane=pane)
    if not pane:
        return
    try:
        pane_driver.claim_schedule(pane)
    except pane_driver.PaneError:
        return  # 這格已經排了一次(同一輪的重試也會觸發)
    pane_driver.spawn_detached([COMMAND, pane], pane)


def _history_path(pane: str):
    from .autoupdate import state_dir

    return state_dir() / f"codex-auto-switch-{re.sub(r'[^A-Za-z0-9]', '_', pane)}.json"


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


def run_detached(args: list[str]) -> int:
    """The detached half: wait for the turn to end, switch account, continue."""
    if len(args) != 1 or not args[0]:
        return 1
    pane = args[0]
    try:
        message = auto_switch(pane)
    except pane_driver.PaneError as exc:
        from .handoff_restart import report_failure

        report_failure(COMMAND, f"窗格 {pane} 的 Codex 額度用完，沒有自動換帳號:{exc}")
        pane_driver.notify(f"{pane} Codex 額度用完，沒有自動換帳號:{exc}")
        return 1
    finally:
        pane_driver.release_schedule(pane)
    pane_driver.notify(message)
    return 0


def auto_switch(pane: str) -> str:
    from .agent_helpers import switch_account

    now = time.time()
    if _recent_switch(pane, now):
        raise pane_driver.PaneError(
            f"{REPEAT_WINDOW // 60} 分鐘內已經自動換過一次帳號，又撞到上限;"
            "可能每個帳號都用完了，或 keepalive 的額度紀錄過期"
        )
    settled, why = pane_driver.wait_settled(pane, pane_agents.CODEX, TURN_END_WAIT)
    if settled is None:
        raise pane_driver.PaneError(f"等不到這一輪結束:{why}")
    message = switch_account(pane)
    _remember_switch(pane, now)
    pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
    if pid is None:
        raise pane_driver.PaneError(f"{message},但找不到新的 Codex 行程;沒有輸入「{CONTINUE_TEXT}」")
    session = pane_driver.codex_status_session(pane, pid)
    pane_driver.type_into_agent(pane, pane_agents.CODEX, session, CONTINUE_TEXT, pid=pid)
    return f"{message};已輸入「{CONTINUE_TEXT}」接著做"
