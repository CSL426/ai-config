"""`acg agents`: inspect and safely restart agent sessions in local herdr panes."""

import argparse
import os
import unicodedata

from .. import agents_restart, codex_archive, hooks, pane_agents, rc_autostart
from ..console import HELP_FLAGS, forced, log_error, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

USAGE = (
    "Usage: {entry} agents list | restart (<窗格> | --stale) [--dry-run]\n"
    "       {entry} agents restart <窗格>... --handoff [--model <id>] [--effort <level>] [--dry-run]\n"
    "       {entry} agents reload-plugins [--dry-run] [--wait]\n"
    "       {entry} agents rc [status|enable|disable]\n"
    "       {entry} agents spawn <claude|codex|agy> [--name <任務>] [--cwd <目錄>]"
    " [--brief <檔> | --prompt <文字>] [--keep] [--account <名稱>]\n"
    "       {entry} agents send <窗格> <文字> | keep <窗格> | close <窗格> | reopen [<對話 id>]"
    " | switch-account <窗格> [--account <名稱>]\n"
    "       {entry} agents agy-accounts [setup --original <名稱> --add <名稱> [--default <名稱>] | remove]\n"
    "       {entry} agents tidy [--dry-run | --yes] [--older-than-hours N]\n"
    "       {entry} agents prune-merged [--repo <dir>] [--yes]\n"
    "       {entry} agents remove-worktree <worktree> [--force]"
)
_RC_USAGE = "Usage: {entry} agents rc [status|enable|disable]"
_RELOAD_PLUGINS_USAGE = "Usage: {entry} agents reload-plugins [--dry-run] [--wait]"
RELOAD_PLUGIN_KINDS_ENV = "AI_CONFIG_RELOAD_PLUGIN_KINDS"


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _stale_label(value: "bool | None") -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "?"


def _run_list() -> int:
    items = agents_restart.list_pane_agents()
    if items is None:
        log_warn("無法讀取本機 herdr（herdr 未安裝或 server 未啟動）")
        return 1
    if not items:
        log_info("本機 herdr 目前沒有支援的 agent 窗格（claude / codex / agy）")
        return 0
    headers = ("PANE", "NAME", "KIND", "SESSION", "RUNNING", "INSTALLED", "STALE", "STATUS")
    rows = [
        (
            item.pane,
            item.name or "-",
            item.kind.name,
            item.session_id or "-",
            item.running_version or "-",
            item.installed_version or "-",
            _stale_label(item.stale),
            item.status or "-",
        )
        for item in items
    ]
    widths = [
        max(_display_width(headers[i]), *(_display_width(row[i]) for row in rows))
        for i in range(len(headers))
    ]
    print("  ".join(_pad(headers[i], widths[i]) for i in range(len(headers))))
    for row in rows:
        print("  ".join(_pad(row[i], widths[i]) for i in range(len(row))))
    return 0


def _print_outcome(outcome: agents_restart.RestartOutcome) -> None:
    tag = f"{outcome.pane} ({outcome.kind})" if outcome.kind else outcome.pane
    if outcome.status in ("restarted", "reloaded", "notified"):
        log_success(f"{tag}: {outcome.detail}")
    elif outcome.status in ("scheduled", "dry_run"):
        log_info(f"{tag}: {outcome.detail}")
    elif outcome.status in ("skipped", "timed_out"):
        log_warn(f"略過 {tag}: {outcome.detail}")
    else:
        log_error(f"失敗 {tag}: {outcome.detail}")


def _usage() -> str:
    return USAGE.format(entry=ENTRYPOINT)


def _run_restart_handoff(args: list[str]) -> int:
    from .. import handoff_restart

    usage_text = _usage()
    if any(token in HELP_FLAGS for token in args):
        log_info(usage_text)
        return 0
    try:
        rest, setup = handoff_restart.take_setup(args)
    except handoff_restart.RestartError as exc:
        log_error(str(exc))
        return 1
    targets = [token for token in rest if token not in ("--dry-run", "--handoff")]
    if not targets or any(token.startswith("-") for token in targets):
        log_error(usage_text)
        return 1
    failed = False
    for outcome in handoff_restart.restart_others(targets, setup, dry_run="--dry-run" in rest):
        _print_outcome(outcome)
        failed = failed or outcome.status == "failed"
    return 1 if failed else 0


def _run_restart(args: list[str]) -> int:
    usage_text = _usage()
    if not args or args[0] in HELP_FLAGS:
        if args and args[0] in HELP_FLAGS:
            log_info(usage_text)
            return 0
        log_error(usage_text)
        return 1

    if "--handoff" in args:
        return _run_restart_handoff(args)
    stale_only = False
    dry_run = False
    targets: list[str] = []
    for token in args:
        if token in HELP_FLAGS:
            log_info(usage_text)
            return 0
        if token == "--stale":
            stale_only = True
        elif token == "--dry-run":
            dry_run = True
        elif token.startswith("-"):
            log_error(f"Unknown option: {token}\n{usage_text}")
            return 1
        else:
            targets.append(token)

    if stale_only and targets:
        log_error(f"不能同時指定 <窗格> 與 --stale\n{usage_text}")
        return 1
    if not stale_only and len(targets) != 1:
        log_error(usage_text)
        return 1

    if stale_only:
        items = agents_restart.list_pane_agents()
        if items is None:
            if not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
                log_warn("這個平台沒有 /proc，無法判斷窗格是否為舊版，也沒有重開任何窗格")
                return 2
            log_error("無法讀取本機 herdr（herdr 未安裝或 server 未啟動）")
            return 1
        targets = [item.pane for item in items if item.stale is True]
        if not targets:
            if not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
                log_warn("這個平台沒有 /proc，無法判斷窗格是否為舊版，也沒有重開任何窗格")
                return 2
            if items and all(item.stale is None for item in items):
                log_warn("所有窗格都無法判斷是否為舊版（版本與執行檔皆讀不到），沒有重開任何窗格")
                return 2
            log_info("沒有需要重開的舊版 agent 窗格")
            return 0

    outcomes = agents_restart.restart_panes(targets, dry_run=dry_run, on_wait=log_info)
    for outcome in outcomes:
        _print_outcome(outcome)
    return 1 if any(o.status == "failed" for o in outcomes) else 0


def _reload_kinds_from_env() -> "set[str] | None":
    raw = os.environ.get(RELOAD_PLUGIN_KINDS_ENV, "").strip()
    if not raw:
        return None
    selected = {token.strip().lower() for token in raw.split(",") if token.strip()}
    valid = selected & set(pane_agents.KINDS)
    return valid or None


def _run_reload_plugins(args: list[str]) -> int:
    usage_text = _RELOAD_PLUGINS_USAGE.format(entry=ENTRYPOINT)
    dry_run = False
    wait = False
    for token in args:
        if token in HELP_FLAGS:
            log_info(usage_text)
            return 0
        if token == "--dry-run":
            dry_run = True
        elif token == "--wait":
            wait = True
        else:
            log_error(f"Unknown option: {token}\n{usage_text}" if token.startswith("-") else usage_text)
            return 1

    outcomes = agents_restart.reload_plugin_panes(
        dry_run=dry_run, kinds=_reload_kinds_from_env(), wait=wait,
    )
    if outcomes is None:
        log_warn("無法讀取本機 herdr（herdr 未安裝或 server 未啟動）")
        return 2
    if not outcomes:
        log_info("本機 herdr 目前沒有支援的 agent 窗格（claude / codex / agy）")
        return 0
    for outcome in outcomes:
        _print_outcome(outcome)
    if any(o.status == "failed" for o in outcomes):
        return 1
    if any(o.status == "timed_out" for o in outcomes):
        return 3
    return 0


def _run_prune_merged(args: list[str]) -> int:
    from pathlib import Path

    from .. import prune_merged

    parser = argparse.ArgumentParser(
        prog=f"{ENTRYPOINT} agents prune-merged", allow_abbrev=False,
        description="預覽同名同 SHA 且合併仍在長期分支的 PR，加 --yes 才刪除本機分支與 worktree。",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), metavar="DIR")
    try:
        options = parser.parse_args(args)
        return prune_merged.prune(options.repo, dry_run=not forced())
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        log_error(f"prune-merged 失敗：{exc}")
        return 1


def _list_strangers() -> None:
    from .. import helper_watch, pane_driver

    try:
        lines = helper_watch.strangers()
    except (OSError, ValueError, pane_driver.PaneError):
        return
    if lines:
        log_info(
            "閒置、沒有人看管的窗格(同分頁沒有 Claude,或還沒收進來),acg 不會關;確定不用了就 herdr pane close <窗格>:\n  "
            + "\n  ".join(lines)
        )


def _run_tidy(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=f"{ENTRYPOINT} agents tidy",
        description="預覽或封存暫存區及已移除 worktree 的 Codex thread，加 --yes 才封存。",
    )
    parser.add_argument("--dry-run", action="store_true", help="只預覽")
    parser.add_argument("--older-than-hours", type=int, metavar="N", help="只處理最後活動超過 N 小時的 thread")
    parser.add_argument("--json", action="store_true", dest="json_output", help="以 JSON 輸出封存與失敗筆數")
    try:
        options = parser.parse_args(args)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1
    if options.older_than_hours is not None and options.older_than_hours < 1:
        log_error("--older-than-hours 必須是正整數")
        return 1
    if not options.json_output:
        _list_strangers()
    try:
        return codex_archive.tidy(
            dry_run=options.dry_run or not forced(),
            older_than_hours=options.older_than_hours, json_output=options.json_output,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        log_error(str(exc))
        return 1


def _has_session_start_hook() -> bool:
    try:
        return hooks.installed(hooks.read_settings(), hooks.MEMORY_ENTRY)
    except (OSError, RuntimeError, ValueError):
        return False


def _run_rc(args: list[str]) -> int:
    usage = _RC_USAGE.format(entry=ENTRYPOINT)
    sub = args[0] if args else "status"
    if sub in HELP_FLAGS:
        log_info(usage)
        return 0
    if len(args) > 1 or sub not in {"status", "enable", "disable"}:
        log_error(usage)
        return 1
    try:
        if sub == "enable":
            rc_autostart.set_enabled(True)
            log_success(
                "已啟用：herdr 裡的 Claude 會自動開啟 Remote Control，"
                f"且 {ENTRYPOINT} agents restart 一律帶 --rc（設定在 claude/remote-control.json）"
            )
            if not _has_session_start_hook():
                log_info(
                    f"提醒：這台尚未安裝 Claude SessionStart hook（{ENTRYPOINT} hooks enable memory-entry "
                    f"或 {ENTRYPOINT} memory enable），新啟動的窗格暫不會自動送出 /remote-control"
                )
            log_info(f"若要同步到其他機器，請執行 {ENTRYPOINT} push claude")
            return 0
        if sub == "disable":
            rc_autostart.set_enabled(False)
            log_info("已關閉：不再自動開啟 herdr 裡 Claude 的 Remote Control")
            return 0
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        log_error(str(exc))
        return 1
    if rc_autostart.enabled():
        log_success("herdr 裡的 Claude 自動開 Remote Control：已啟用（remote_control: always）")
        if not _has_session_start_hook():
            log_warn(
                f"這台尚未安裝 Claude SessionStart hook（{ENTRYPOINT} hooks enable memory-entry "
                f"或 {ENTRYPOINT} memory enable），重開機恢復的窗格不會自動送出 /remote-control"
            )
    else:
        log_info(
            "herdr 裡的 Claude 自動開 Remote Control：未啟用"
            f"（開啟：{ENTRYPOINT} agents rc enable）"
        )
    return 0


def run_agents(args: list[str]) -> int:
    usage_text = _usage()
    action = args[0] if args else "list"
    if action in HELP_FLAGS:
        log_info(usage_text)
        return 0
    if action == "list":
        if args[1:] in (["--help"], ["-h"]):
            log_info(usage_text)
            return 0
        if len(args) > 1:
            log_error(usage_text)
            return 1
        return _run_list()
    if action == "restart":
        return _run_restart(args[1:])
    if action == "reload-plugins":
        return _run_reload_plugins(args[1:])
    if action == "rc":
        return _run_rc(args[1:])
    if action == "prune-merged":
        return _run_prune_merged(args[1:])
    if action == "tidy":
        return _run_tidy(args[1:])
    from .agents_helpers import HELPER_ACTIONS, run_agents_helper

    if action in HELPER_ACTIONS:
        return run_agents_helper(args)
    log_error(usage_text)
    return 1
