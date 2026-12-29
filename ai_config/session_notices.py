"""What a session is told about itself when it starts.

`agents list` knows when a pane runs an older binary than the one
installed, but the session in that pane never heard it: it kept running
the old version through every `/clear`. SessionStart fires on each clear,
compact and resume, so the hook tells it there.

Only what can be checked without running anything: a hook has a few
seconds, and `claude --version` alone can take most of them.
"""

import contextlib
import io
import json
import os
import sys
from pathlib import Path

from . import pane_agents

_MAX_DEPTH = 64
# collect() 在 hook 的輸入裡加上這一欄:是哪個工具的 session 在開場
CALLER = "acg_caller"


def _own_agent(kind: "pane_agents.Kind", self_pid: int, proc_root: Path) -> "int | None":
    """The nearest `kind` process above this hook: the session that called it.

    Not just any ancestor: a `claude -p` run inside the pane inherits the
    pane id, and the interactive one above it is not the one asking.
    """
    current = self_pid
    for _ in range(_MAX_DEPTH):
        if current <= 1:
            return None
        current = pane_agents._read_ppid(proc_root / str(current))
        if current > 1 and pane_agents._matches_proc_kind(proc_root / str(current), kind)[0]:
            return current
    return None


def is_the_panes_own(
    kind: "pane_agents.Kind", *, proc_root: "Path | None" = None, self_pid: "int | None" = None,
) -> bool:
    """Whether the session calling this hook is the one in its pane, not a child it started; True when unknown."""
    root = proc_root if proc_root is not None else pane_agents.PROC_ROOT
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    if not pane or not pane_agents._is_proc_available(root):
        return True
    pid = pane_agents.pane_pid(
        pane, kind, socket_path=os.environ.get("HERDR_SOCKET_PATH", "").strip(), proc_root=root,
    )
    caller = _own_agent(kind, self_pid or os.getpid(), root)
    return pid is None or caller is None or pid == caller


def stale_line(
    kind: "pane_agents.Kind",
    *,
    proc_root: "Path | None" = None,
    claude_home: "Path | None" = None,
    self_pid: "int | None" = None,
    socket_path: "str | None" = None,
) -> str:
    """One line for a session whose own pane runs an old `kind`; "" when not, or unknown."""
    root = proc_root if proc_root is not None else pane_agents.PROC_ROOT
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    if not pane or not pane_agents._is_proc_available(root):
        return ""
    if socket_path is None:
        # 不問 herdr(那要開子行程);下面比對祖先行程,窗格編號撞到別的 herdr session 也認得出來
        socket_path = os.environ.get("HERDR_SOCKET_PATH", "").strip()
    pid = pane_agents.pane_pid(
        pane, kind, socket_path=socket_path, proc_root=root, claude_home=claude_home,
    )
    # 窗格裡找到的行程要是叫起這個 hook 的那個,才是在說「你」
    if pid is None or pid != _own_agent(kind, self_pid or os.getpid(), root):
        return ""
    installed_exe = pane_agents.installed_exe(kind)
    installed = pane_agents.parse_exe_version(installed_exe, kind)
    running = pane_agents.running_version(kind, pid, proc_root=root, claude_home=claude_home)
    is_stale = pane_agents.stale(
        running, installed,
        running_exe=pane_agents.running_exe(pid, proc_root=root), installed_exe=installed_exe,
    )
    if is_stale is not True:
        return ""
    # 路徑不同也算:可能是降版,所以只說兩邊是什麼,不說哪個比較新
    now = running or "啟動時的執行檔"
    there = installed or "另一個執行檔"
    return (
        f"acg:這個窗格({pane})的 {kind.name} 跑的是 {now},這台裝的是 {there}。"
        f"請告訴使用者:要換成裝好的版本,可以 `acg agents restart {pane}`(這一輪結束後在原窗格重開、"
        "接回同一段對話),或寫交接後開新的 session。"
    )


COMMAND = "__agent-notices"
_MAX_INPUT = 4 * 1024 * 1024


def collect(kind: "pane_agents.Kind", value: dict) -> list[str]:
    """Every SessionStart notice for a `kind` session; one that breaks is skipped, not fatal."""
    from . import memory_hooks

    lines: list[str] = []
    for notice in memory_hooks.SESSION_NOTICES:
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                notice({**value, CALLER: kind.name})
        except Exception as exc:  # noqa: BLE001 — 一則提醒壞掉不能讓其他的也說不出來
            from .shared_hooks import _log

            _log(COMMAND, f"{getattr(notice, '__name__', notice)}: {exc!r}")
            continue
        lines.extend(line for line in buffer.getvalue().splitlines() if line.strip())
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        line = stale_line(kind)
        if line:
            lines.append(line)
    return lines


def run(args: list[str]) -> int:
    """Codex and Antigravity call this at SessionStart; it answers in Claude Code's JSON.

    Antigravity's adapter keeps only `additionalContext` (plain text fails
    its protojson parse), and Codex reads the same field.
    """
    kind = pane_agents.get_kind(args[0]) if len(args) == 1 else None
    if kind is None or kind == pane_agents.CLAUDE:
        # Claude 有自己的 memory-entry hook,那裡還要修日誌入口、開 RC
        return 0
    try:
        raw = sys.stdin.read(_MAX_INPUT + 1)
        value = json.loads(raw) if raw.strip() and len(raw) <= _MAX_INPUT else {}
    except ValueError:
        value = {}
    if not isinstance(value, dict) or value.get("hook_event_name") != "SessionStart":
        return 0
    lines = collect(kind, value)
    if lines:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "SessionStart", "additionalContext": "\n".join(lines),
        }}, ensure_ascii=False))
    return 0
