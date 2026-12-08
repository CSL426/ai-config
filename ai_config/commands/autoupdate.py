"""`acg autoupdate`: keep acg and the AI CLIs on this machine current."""

from .. import autoupdate
from ..console import log_error, log_header, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

USAGE = (
    "Usage: {entry} autoupdate "
    "[status|enable [時]|disable|run|restart-sessions [status|enable|disable]]"
)
_RESTART_SESSIONS_USAGE = (
    "Usage: {entry} autoupdate restart-sessions [status|enable|disable]"
)


def _local(stamp: str) -> str:
    from datetime import datetime

    try:
        return f"{datetime.fromisoformat(stamp).astimezone():%Y-%m-%d %H:%M}"
    except ValueError:
        return stamp


def _status() -> int:
    log_header("Auto-update")
    state = autoupdate.status()
    if state["installed"]:
        log_success(
            f"已啟用,每晚 {state['time'] or '?'} 先更新 acg、Claude Code、Codex、"
            "Antigravity,再上傳記憶(若自動上傳也開著)"
        )
    else:
        log_info("未啟用")
        log_info(
            f"啟用:{ENTRYPOINT} autoupdate enable [時];"
            "跟每天自動上傳記憶共用同一個每晚排程與時段"
        )
    if state.get("restart_sessions"):
        log_info("更新後自動重開舊版 agent 窗格：已啟用（acg agents restart --stale）")
    else:
        log_info(
            f"更新後自動重開舊版 agent 窗格：未啟用"
            f"（開啟：{ENTRYPOINT} autoupdate restart-sessions enable）"
        )
    last = autoupdate.last_run()
    if last is None:
        log_info("還沒有執行紀錄")
        return 0
    print(f"  上次執行 {_local(last['when'])}")
    for step in last["steps"]:
        print(f"    {step.line()}")
    if any(not step.ok for step in last["steps"]):
        log_warn(f"有工具沒更新成功;處理後可用 {ENTRYPOINT} autoupdate run 立即重跑")
    elif any(step.warn for step in last["steps"]):
        log_warn(f"有工具需要處理(⚠ 那行);處理後可用 {ENTRYPOINT} autoupdate run 確認")
    return 0


def _run_restart_sessions(args: list) -> int:
    sub = args[0] if args else "status"
    if sub in {"--help", "-h"}:
        log_info(_RESTART_SESSIONS_USAGE.format(entry=ENTRYPOINT))
        return 0
    if len(args) > 1 or sub not in {"status", "enable", "disable"}:
        log_error(_RESTART_SESSIONS_USAGE.format(entry=ENTRYPOINT))
        return 1
    if sub == "enable":
        autoupdate.set_restart_sessions(True)
        log_success("已啟用：每晚自動更新完成後會執行 acg agents restart --stale")
        if not autoupdate.status()["installed"]:
            log_info(f"提醒：目前尚未啟用每晚自動更新（{ENTRYPOINT} autoupdate enable [時]）")
        return 0
    if sub == "disable":
        autoupdate.set_restart_sessions(False)
        log_info("已關閉：每晚自動更新後不再自動重開舊版 agent 窗格")
        return 0
    if autoupdate.restart_sessions_enabled():
        log_success("更新後自動重開舊版 agent 窗格：已啟用（acg agents restart --stale）")
    else:
        log_info(
            f"更新後自動重開舊版 agent 窗格：未啟用"
            f"（開啟：{ENTRYPOINT} autoupdate restart-sessions enable）"
        )
    return 0


def run_autoupdate(args: list) -> int:
    action = args[0] if args else "status"
    if action in {"--help", "-h"}:
        log_info(USAGE.format(entry=ENTRYPOINT))
        return 0
    try:
        if action == "status" and len(args) <= 1:
            return _status()
        if action == "enable" and len(args) <= 2:
            hour = int(args[1]) if len(args) == 2 else None
            for line in autoupdate.enable(hour):
                log_info(line)
            return 0
        if action == "disable" and len(args) == 1:
            for line in autoupdate.disable():
                log_info(line)
            return 0
        if action == "run" and len(args) == 1:
            return autoupdate.run()
        if action == "restart-sessions":
            return _run_restart_sessions(args[1:])
    except (OSError, RuntimeError, ValueError) as exc:
        log_error(str(exc))
        return 1
    log_error(USAGE.format(entry=ENTRYPOINT))
    return 1
