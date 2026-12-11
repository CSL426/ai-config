"""`acg autoupdate`: keep acg and the AI CLIs on this machine current."""

from .. import autoupdate
from ..console import log_error, log_header, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

USAGE = (
    "Usage: {entry} autoupdate "
    "[status|enable [時]|disable|run|restart-sessions [status|enable|disable]"
    "|reload-plugins [status|enable|disable]|tidy [status|enable|disable]]"
)
_RESTART_SESSIONS_USAGE = (
    "Usage: {entry} autoupdate restart-sessions [status|enable|disable]"
)
_RELOAD_PLUGINS_USAGE = (
    "Usage: {entry} autoupdate reload-plugins [status|enable|disable]"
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
    if state.get("reload_plugins"):
        log_info("plugin 更新後自動重新載入閒置窗格：已啟用（acg agents reload-plugins）")
    else:
        log_info(
            f"plugin 更新後自動重新載入閒置窗格：未啟用"
            f"（開啟：{ENTRYPOINT} autoupdate reload-plugins enable）"
        )
    log_info(_tidy_status(state["tidy"]))
    last = autoupdate.last_run()
    if last is None:
        log_info("還沒有執行紀錄")
        return 0
    print(f"  上次執行 {_local(last['when'])}")
    for step in last["steps"]:
        print(f"    {step.line()}")
    if any(not step.ok for step in last["steps"]):
        log_warn(f"上次有步驟失敗。工具更新可用 {ENTRYPOINT} autoupdate run 重跑")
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
        from .. import pane_agents

        autoupdate.set_restart_sessions(True)
        log_success("已啟用：每晚自動更新完成後會執行 acg agents restart --stale")
        if not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
            log_warn("提醒：這個平台沒有 /proc，每晚排程無法判斷窗格是否為舊版或自動重開")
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


def _run_reload_plugins(args: list) -> int:
    sub = args[0] if args else "status"
    if sub in {"--help", "-h"}:
        log_info(_RELOAD_PLUGINS_USAGE.format(entry=ENTRYPOINT))
        return 0
    if len(args) > 1 or sub not in {"status", "enable", "disable"}:
        log_error(_RELOAD_PLUGINS_USAGE.format(entry=ENTRYPOINT))
        return 1
    if sub == "enable":
        from .. import pane_agents

        autoupdate.set_reload_plugins(True)
        log_success(
            "已啟用：acg plugin 更新成新版後會自動對閒置窗格執行 acg agents reload-plugins"
        )
        if not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
            log_warn(
                "提醒：這個平台沒有 /proc，Claude Code 仍會送出 /reload-plugins，"
                "但 Codex 與 Antigravity 窗格會略過"
            )
        return 0
    if sub == "disable":
        autoupdate.set_reload_plugins(False)
        log_info("已關閉：plugin 更新後不再自動重新載入閒置窗格")
        return 0
    if autoupdate.reload_plugins_enabled():
        log_success("plugin 更新後自動重新載入閒置窗格：已啟用（acg agents reload-plugins）")
    else:
        log_info(
            f"plugin 更新後自動重新載入閒置窗格：未啟用"
            f"（開啟：{ENTRYPOINT} autoupdate reload-plugins enable）"
        )
    return 0


def _tidy_status(enabled: bool) -> str:
    if enabled:
        return f"夜間 Codex 封存已啟用（關閉：{ENTRYPOINT} autoupdate tidy disable）"
    return f"夜間 Codex 封存已關閉（開啟：{ENTRYPOINT} autoupdate tidy enable）"


def _run_tidy(args: list) -> int:
    usage = f"Usage: {ENTRYPOINT} autoupdate tidy [status|enable|disable]"
    if args in (["--help"], ["-h"]):
        log_info(usage)
        return 0
    if args in (["enable"], ["disable"]):
        autoupdate.set_tidy(args[0] == "enable")
        if args == ["enable"]:
            from .. import pane_agents

            if not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
                log_warn("提醒：這個平台沒有 /proc，夜間 Codex 封存執行時會自動略過")
    elif args not in ([], ["status"]):
        log_error(usage)
        return 1
    log_info(_tidy_status(autoupdate.tidy_enabled()))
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
        if action == "tidy":
            return _run_tidy(args[1:])
        if action == "restart-sessions":
            return _run_restart_sessions(args[1:])
        if action == "reload-plugins":
            return _run_reload_plugins(args[1:])
    except (OSError, RuntimeError, ValueError) as exc:
        log_error(str(exc))
        return 1
    log_error(USAGE.format(entry=ENTRYPOINT))
    return 1
