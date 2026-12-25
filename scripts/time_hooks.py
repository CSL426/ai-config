"""Check and time the busy hooks and the status line of an installed layout: with and without acg-hook.

Usage: time_hooks.py <entry>
<entry> is the ai-config on PATH: the launcher on Windows, the link elsewhere
(where the hooks run the acg-hook link beside it). AI_CONFIG_SHARE_DIR says
where its versions are. CI runs this on every build; it writes only to a
temporary directory and, for one moment, moves the gate out of the way.
"""

import base64
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

RUNS = 15
SHOWN = {"__handoff-statusline": ["model | t | Context 71% · 建議準備 /acg handoff", "bar"]}


def main() -> int:
    entry = Path(sys.argv[1])
    share = Path(os.environ["AI_CONFIG_SHARE_DIR"])
    version = (share / "versions" / "active").read_text(encoding="utf-8").strip()
    app = share / "versions" / version / "app"
    gate = app / ("acg-hook.exe" if os.name == "nt" else "acg-hook")
    if not gate.is_file():
        print(f"✗ {gate} 不在這個版本裡")
        return 1
    # Windows 由啟動器挑;其他平台 hook 直接指向旁邊的連結
    fast = entry if os.name == "nt" else entry.with_name("acg-hook")

    # macOS 的暫存目錄在 /var 這個連結底下,狀態列不往連結底下寫東西
    work = Path(tempfile.mkdtemp()).resolve()
    rules = work / "claude" / "command-guard.json"
    rules.parent.mkdir()
    rules.write_text(json.dumps({
        "rules": [{"name": "gh", "command": r"gh\s+auth\s+switch\b", "reason": "E2E-REASON"}],
    }), encoding="utf-8")
    env = {**os.environ, "HOME": str(work), "USERPROFILE": str(work), "AI_CONFIG_REPO": str(work)}
    own_line = base64.urlsafe_b64encode(
        json.dumps({"type": "command", "command": "printf 'model | t\\nbar\\n'"}).encode()).decode()

    def payload(command: str) -> bytes:
        return json.dumps({
            "session_id": "e2e", "cwd": str(work), "hook_event_name": "PostToolUse",
            "tool_name": "Bash", "tool_input": {"command": command}, "context_window": {"used_percentage": 71},
        }).encode()

    def run(program: Path, hook: str, command: str) -> subprocess.CompletedProcess:
        arguments = {"__command-guard": [str(work)], "__handoff-statusline": [own_line, "70"]}.get(hook, [])
        return subprocess.run(
            [str(program), hook, *arguments], input=payload(command), capture_output=True, env=env, timeout=60,
            check=False,
        )

    def timed(program: Path, hook: str, command: str) -> float:
        run(program, hook, command)
        taken = []
        for _ in range(RUNS):
            start = time.perf_counter()
            done = run(program, hook, command)
            taken.append((time.perf_counter() - start) * 1000)
            shown = done.stdout.decode().splitlines()
            assert (done.returncode, done.stderr, shown) == (0, b"", SHOWN.get(hook, [])), done
        return statistics.median(taken)

    hooks = {
        "__command-guard": "git status", "__commit-style": "git status", "__handoff-reminder": "x",
        "__handoff-statusline": "x",
    }
    with_gate = {hook: timed(fast, hook, command) for hook, command in hooks.items()}
    blocked = run(fast, "__command-guard", "ls; gh auth switch")
    bad_subject = run(fast, "__commit-style", "git commit -m wip")
    aside = gate.with_name(f"{gate.name}.aside")
    gate.rename(aside)
    try:
        without = {hook: timed(entry, hook, command) for hook, command in hooks.items()}
        expected = run(entry, "__command-guard", "ls; gh auth switch")
        expected_subject = run(entry, "__commit-style", "git commit -m wip")
    finally:
        aside.rename(gate)

    for hook in hooks:
        print(f"  {hook}: Python {without[hook]:.0f} ms, acg-hook {with_gate[hook]:.1f} ms")
    failures = []
    for name, ours, python in (("指令攔截", blocked, expected), ("commit 檢查", bad_subject, expected_subject)):
        if (ours.returncode, ours.stdout, ours.stderr) != (python.returncode, python.stdout, python.stderr):
            failures.append(f"{name}經過 acg-hook 的結果不同:{ours} / {python}")
    if b"E2E-REASON" not in blocked.stdout + blocked.stderr:
        failures.append(f"該擋的指令沒有被擋:{blocked}")
    # 換成別的程式都該快上好幾倍;沒有的話是根本沒走到 acg-hook
    failures += [f"{hook} 沒有比較快" for hook in hooks if with_gate[hook] * 2 > without[hook]]
    for failure in failures:
        print(f"✗ {failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
