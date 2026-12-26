"""`acg waiting`: the sessions that stopped and wait for the user, on every machine that can be asked."""

import socket

from .. import waiting
from ..console import log_error, log_header, log_info, log_warn
from ..paths import ENTRYPOINT

USAGE = "Usage: {entry} waiting [--here] [--json]"


def _show(item: waiting.Waiting, this_machine: str) -> None:
    where = f"{item.machine or this_machine}{' ' + item.pane if item.pane else ''}"
    waited = waiting.age(item.since)
    tool = "" if item.tool == "claude" else f" · {item.tool}"
    print(f"  {item.name or '(未命名)'}  [{where}{tool}]{'  等了 ' + waited if waited else ''}")
    for ask in item.asks or ("停在確認畫面,要到那格去按",):
        print(f"      {ask}")


def run_waiting(args: "list[str]") -> int:
    if args and args[0] in {"--help", "-h"}:
        log_info(USAGE.format(entry=ENTRYPOINT))
        return 0
    if len(set(args)) != len(args) or set(args) - {"--here", "--json"}:
        log_error(USAGE.format(entry=ENTRYPOINT))
        return 1
    found, silent = (waiting.here(), []) if "--here" in args else waiting.everywhere()
    # 等最久的在最上面;不知道時間的放最後
    found.sort(key=lambda item: item.since or "9999")
    if "--json" in args:
        print(waiting.dump(found))
        return 0
    this_machine = socket.gethostname()
    asking = [item for item in found if item.state != waiting.STOPPED]
    stopped = [item for item in found if item.state == waiting.STOPPED]
    log_header("Waiting")
    if asking:
        print(f"等你回覆({len(asking)}):")
        for item in asking:
            _show(item, this_machine)
    else:
        log_info("沒有 session 在等你回覆")
    if stopped:
        print(f"\n停著,但最後沒有問句({len(stopped)}):")
        for item in stopped:
            _show(item, this_machine)
    for label, why in silent:
        log_warn(f"{label}:{why}")
    return 0
