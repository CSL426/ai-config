"""`acg msg`: talk to other live agent sessions by name."""

import os
import shutil

from .. import messaging
from ..console import log_error, log_info, log_success
from ..paths import ENTRYPOINT

_USAGE = (
    "Usage: {entry} msg list [--remote] | setup [--print] | "
    "send <名稱、id、pid 或 窗格@機器> <訊息> [--wait [秒]] [--from <我的名稱>]"
)
_DEFAULT_WAIT = 300.0


def _nameless(peer: messaging.Peer) -> bool:
    """Codex and Antigravity have no name of their own; the pane's is the one people use."""
    return not peer.name or peer.name.startswith("helper-")


def _list(remote: bool = False) -> int:
    # 遠端機器要連 SSH:只有明講 --remote 才列
    far, silent = messaging.remote_peers() if remote else ([], [])
    for machine in silent:
        log_info(f"{machine} 沒有回應(herdr 存的 SSH 機器);用 herdr machine status 檢查")
    peers = [*messaging.list_peers(), *far]
    if not peers:
        log_info("沒有找到在線上的 session")
        log_info("Codex 與 Antigravity 要在 herdr 的窗格裡開才收得到")
        return 0
    shared = messaging.shared_ids(peers)
    labels = messaging.pane_labels() if any(messaging.local_pane(peer) and _nameless(peer) for peer in peers) else {}
    for peer in peers:
        mark = "○" if peer.unreachable else "●"
        tool = f"{peer.tool} {peer.account}".strip()
        label = labels.get(messaging.local_pane(peer), "") if _nameless(peer) else ""
        name = label or peer.name or "(未命名)"
        where = f"  {peer.cwd}" if peer.cwd else ""
        # 平常 id 就夠辨識;撞 id 時才補 pid,免得兩行長得一模一樣
        ident = f"{peer.id[:13]} pid {peer.pid}" if peer.id in shared and peer.pid else peer.id[:13]
        if peer.pane:
            ident += f" · herdr {peer.pane}"
        if peer.machine:
            ident = f"{peer.id}@{peer.machine}"
        print(f"  {mark} {tool:<10} {name}  [{ident}]  {peer.status}{where}")
    if any(peer.unreachable for peer in peers):
        log_info("● 收得到訊息;○ 目前收不到,送給它會說明原因")
    if messaging.outside_herdr_agy(peers):
        _herdr_hint()
    return 0


def _herdr_hint() -> None:
    if shutil.which("herdr"):
        log_info("Antigravity 要在 herdr 的窗格裡開才收得到:先執行 herdr,再在裡面開 agy")
        return
    log_info("Antigravity 要在 herdr 的窗格裡開才收得到;herdr 沒裝,安裝方式:")
    if os.name == "nt":
        print('    powershell -ExecutionPolicy Bypass -c "irm https://herdr.dev/install.ps1 | iex"')
    else:
        print("    curl -fsSL https://herdr.dev/install.sh | sh")


def _send(args: list) -> int:
    wait = 0.0
    sender = ""
    rest = list(args)
    if "--from" in rest:
        index = rest.index("--from")
        if index + 1 >= len(rest):
            log_error(_USAGE.format(entry=ENTRYPOINT))
            return 1
        sender = rest[index + 1]
        del rest[index:index + 2]
    if "--wait" in rest:
        index = rest.index("--wait")
        rest.pop(index)
        wait = _DEFAULT_WAIT
        if index < len(rest):
            try:
                wait = float(rest[index])
                rest.pop(index)
            except ValueError:
                pass
    if len(rest) != 2:
        log_error(_USAGE.format(entry=ENTRYPOINT))
        return 1
    target, text = rest
    peer, reply = messaging.send(target, text, wait=wait, sender=sender)
    tool = f"{peer.tool} {peer.account}".strip()  # Claude 沒有帳號欄
    log_success(f"已送到 {peer.label}({tool})")
    if wait:
        print()
        print(reply or "(對方這一輪沒有文字回覆)")
    return 0


def _setup(print_only: bool = False) -> int:
    path = messaging.write_channel_config()
    log_success(f"已寫入 Claude channel 設定:{path}")
    if print_only:
        print(messaging.shell_block())
        return 0
    try:
        rc, changed = messaging.install_shell_block()
    except (OSError, messaging.MessagingError) as exc:
        log_error(f"沒辦法寫入 shell 設定:{exc};請自己把下面這段加進去")
        print(messaging.shell_block())
        return 1
    log_success(f"{'已寫入' if changed else '已經是最新的'} {rc} 裡的 acg msg 區塊;開新的終端機後生效")
    log_info("在 herdr 窗格裡的 Claude、Codex、Antigravity 都直接走 herdr 收得到;")
    log_info("不在 herdr 裡的 Claude 才需要用 claude-msg 開(啟動時會問一次 development channel,按 Enter 即可)")
    log_info("不在 herdr 裡的 Codex 與 Antigravity 改用 -p/exec 另開一輪")
    if os.name == "nt" and _profile_blocked():
        # Windows 用戶端預設執行原則是 Restricted,$PROFILE 根本不會載入
        log_info("PowerShell 目前不載入 $PROFILE;要讓函式生效,執行一次:")
        log_info("  Set-ExecutionPolicy -Scope CurrentUser RemoteSigned")
    return 0


def _profile_blocked() -> bool:
    import subprocess

    from ..subproc import NATIVE

    try:
        policy = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", "Get-ExecutionPolicy"],
            capture_output=True, text=True, **NATIVE, check=False, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return policy in {"Restricted", "AllSigned"}


def run_msg(args: list) -> int:
    action = args[0] if args else "list"
    # 只看子指令後的第一個詞:訊息內容本身可以提到 --help
    if action in {"--help", "-h"} or args[1:2] in (["--help"], ["-h"]):
        log_info(_USAGE.format(entry=ENTRYPOINT))
        return 0
    try:
        if action == "list" and args[1:] in ([], ["--remote"]):
            return _list(remote=args[1:] == ["--remote"])
        if action == "setup" and args[1:] in ([], ["--print"]):
            return _setup(print_only=args[1:] == ["--print"])
        if action == "send":
            return _send(args[1:])
    except messaging.MessagingError as exc:
        log_error(str(exc))
        return 1
    log_error(_USAGE.format(entry=ENTRYPOINT))
    return 1
