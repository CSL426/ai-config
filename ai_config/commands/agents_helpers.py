"""CLI handlers for herdr helper recruitment, messaging, and Codex account switching."""

import argparse
from pathlib import Path

from .. import agent_helpers, helper_watch, messaging
from ..console import log_error
from ..paths import ENTRYPOINT

HELPER_ACTIONS = frozenset({
    "spawn", "send", "keep", "close", "reopen", "switch-account", "remove-worktree",
})


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=f"{ENTRYPOINT} agents")
    sub = parser.add_subparsers(dest="action", required=True)
    spawn = sub.add_parser("spawn", help="招募同一個 herdr workspace 的幫手")
    spawn.add_argument("kind", choices=tuple(agent_helpers._TOOL_NAMES))
    spawn.add_argument("--name", default="", help="窗格標籤中的任務名稱")
    spawn.add_argument("--cwd", type=Path, help="幫手的工作目錄")
    task = spawn.add_mutually_exclusive_group()
    task.add_argument("--brief", type=Path, help="幫手收到的交辦檔路徑")
    task.add_argument("--prompt", default="", help="幫手收到的第一則任務")
    spawn.add_argument("--keep", action="store_true", help="做完也留著，不自動關閉")
    send = sub.add_parser("send", help="在輸入框空白時送出文字")
    send.add_argument("pane", metavar="窗格")
    send.add_argument("text", metavar="文字")
    sub.add_parser("close", help="關閉 acg 建立的幫手窗格").add_argument("pane", metavar="窗格")
    sub.add_parser("keep", help="讓一次性的幫手留著，不自動關閉").add_argument("pane", metavar="窗格")
    sub.add_parser("reopen", help="列出關掉的幫手，或接回其中一段對話").add_argument(
        "session", nargs="?", default="", metavar="對話 id",
    )
    remove = sub.add_parser("remove-worktree", help="確認沒有 herdr 窗格停在裡面才移除 worktree")
    remove.add_argument("worktree", type=Path, metavar="worktree")
    remove.add_argument("--force", action="store_true", help="照 git worktree remove --force")
    sub.add_parser("switch-account", help="把額度用完的 Codex 對話接回到另一個帳號").add_argument(
        "pane", metavar="窗格",
    )
    return parser


def run_agents_helper(args: list[str]) -> int:
    """Handle a helper subcommand, including its action token in args[0]."""
    try:
        options = vars(_parser().parse_args(args))
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1
    action = options.pop("action")
    if action == "remove-worktree":
        # cli_dispatch 先吃掉了全域的 --force/--yes,這裡要從 console 讀回來
        from ..console import forced

        options["force"] = bool(options.get("force")) or forced()
    handler = {
        "spawn": agent_helpers.spawn,
        "send": agent_helpers.send,
        "keep": helper_watch.keep,
        "close": agent_helpers.close,
        "reopen": helper_watch.reopen,
        "remove-worktree": agent_helpers.remove_worktree,
        "switch-account": agent_helpers.switch_account,
    }[action]
    try:
        print(handler(**options))
    except (agent_helpers.HelperError, messaging.MessagingError, OSError, RuntimeError, ValueError) as exc:
        log_error(str(exc))
        return 1
    return 0
