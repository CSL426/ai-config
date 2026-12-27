"""CLI handlers for herdr helper recruitment, messaging, and Codex account switching."""

import argparse
from pathlib import Path

from .. import agent_helpers, agy_accounts, helper_watch, messaging
from ..console import log_error
from ..paths import ENTRYPOINT

HELPER_ACTIONS = frozenset({
    "spawn", "send", "keep", "close", "reopen", "switch-account", "remove-worktree", "agy-accounts",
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
    spawn.add_argument("--model", help="指定 Codex 或 Claude 模型")
    spawn.add_argument("--effort", help="指定 Codex 或 Claude 推理強度")
    spawn.add_argument("--account", default="", help="用哪個 Antigravity 帳號（只適用於 agy）")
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
    switch = sub.add_parser("switch-account", help="把 Codex 或 Antigravity 的對話接回到另一個帳號")
    switch.add_argument("pane", metavar="窗格")
    switch.add_argument("--account", default="", help="換到哪個 Antigravity 帳號")
    agy = sub.add_parser("agy-accounts", help="這台電腦的 Antigravity 帳號：列出、設定或拿掉")
    agy.add_argument("step", nargs="?", default="list", choices=("list", "setup", "remove"))
    agy.add_argument("--original", default="", help="目前這個帳號的名稱")
    agy.add_argument("--add", action="append", default=[], metavar="名稱", help="要多加的帳號，可重複")
    agy.add_argument("--default", default="", help="直接打 agy 時用哪個（預設是原本的）")
    return parser


def _agy_accounts(step: str, original: str, add: list[str], default: str) -> str:
    if step == "list":
        return agy_accounts.describe()
    if step == "remove":
        return "\n".join(agy_accounts.remove())
    if not original or not add:
        raise ValueError("要給名稱：acg agents agy-accounts setup --original <現在的帳號> --add <另一個帳號>")
    lines = agy_accounts.setup(original, add, default)
    return "\n".join([*lines, *(f"用 agy {name} 登入另一個 Google 帳號（已登入就不用）" for name in add)])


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
        "agy-accounts": _agy_accounts,
    }[action]
    try:
        print(handler(**options))
    except (agent_helpers.HelperError, messaging.MessagingError, OSError, RuntimeError, ValueError) as exc:
        log_error(str(exc))
        return 1
    return 0
