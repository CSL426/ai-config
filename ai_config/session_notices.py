"""What a session is told about itself when it starts.

`agents list` knows when a pane runs an older binary than the one
installed, but the session in that pane never heard it: it kept running
the old version through every `/clear`. SessionStart fires on each clear,
compact and resume, so the hook tells it there.

Only what can be checked without running anything: a hook has a few
seconds, and `claude --version` alone can take most of them.
"""

import os
from pathlib import Path

from . import pane_agents

_MAX_DEPTH = 64


def _is_ancestor(pid: int, self_pid: int, proc_root: Path) -> bool:
    current = self_pid
    for _ in range(_MAX_DEPTH):
        if current == pid:
            return True
        if current <= 1:
            return False
        current = pane_agents._read_ppid(proc_root / str(current))
    return False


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
    pid = pane_agents.pane_pid(
        pane, kind, socket_path=socket_path, proc_root=root, claude_home=claude_home,
    )
    # 窗格裡找到的行程要是叫起這個 hook 的那個,才是在說「你」
    if pid is None or not _is_ancestor(pid, self_pid or os.getpid(), root):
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
