"""`acg agents`: inspect and safely restart agent sessions in local herdr panes."""

import argparse
import unicodedata

from .. import agents_restart, codex_archive
from ..console import HELP_FLAGS, forced, log_error, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

USAGE = (
    "Usage: {entry} agents list | restart (<窗格> | --stale) [--dry-run]\n"
    "       {entry} agents spawn <claude|codex|agy> [--name <任務>] [--cwd <目錄>]"
    " [--brief <檔> | --prompt <文字>]\n"
    "       {entry} agents send <窗格> <文字> | close <窗格> | switch-account <窗格>\n"
    "       {entry} agents tidy [--dry-run | --yes] [--older-than-hours N]\n"
    "       {entry} agents remove-worktree <worktree> [--force]"
)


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
    if outcome.status == "restarted":
        log_success(f"{tag}: {outcome.detail}")
    elif outcome.status in ("scheduled", "dry_run"):
        log_info(f"{tag}: {outcome.detail}")
    elif outcome.status == "skipped":
        log_warn(f"略過 {tag}: {outcome.detail}")
    else:
        log_error(f"失敗 {tag}: {outcome.detail}")


def _usage() -> str:
    return USAGE.format(entry=ENTRYPOINT)


def _run_restart(args: list[str]) -> int:
    usage_text = _usage()
    if not args or args[0] in HELP_FLAGS:
        if args and args[0] in HELP_FLAGS:
            log_info(usage_text)
            return 0
        log_error(usage_text)
        return 1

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
            log_error("無法讀取本機 herdr（herdr 未安裝或 server 未啟動）")
            return 1
        targets = [item.pane for item in items if item.stale is True]
        if not targets:
            log_info("沒有需要重開的舊版 agent 窗格")
            return 0

    outcomes = agents_restart.restart_panes(targets, dry_run=dry_run)
    for outcome in outcomes:
        _print_outcome(outcome)
    return 1 if any(o.status == "failed" for o in outcomes) else 0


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
    try:
        return codex_archive.tidy(
            dry_run=options.dry_run or not forced(),
            older_than_hours=options.older_than_hours, json_output=options.json_output,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        log_error(str(exc))
        return 1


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
    if action == "tidy":
        return _run_tidy(args[1:])
    from .agents_helpers import HELPER_ACTIONS, run_agents_helper

    if action in HELPER_ACTIONS:
        return run_agents_helper(args)
    log_error(usage_text)
    return 1
