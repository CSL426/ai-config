"""Refresh herdr sidebar metadata from a Codex or Antigravity hook."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import sys
import time
from pathlib import Path
from typing import NamedTuple

from . import autoupdate, pane_agents, pane_driver
from .locking import exclusive_lock
from .safety import assert_safe_write_target

MAX_INPUT = 1024 * 1024
# Keep private hostnames out of the public checkout.
_HOST_LABELS = {
    "3d43efc2583564fccbf44add364c4ef2ff1cce0b3e1cd39e5142d9ed9a41742d": "A4000",
    "8f0a9e60ac2f7cd6966b0895bc06225932a39f3d4e1d51fa5e0876b16a5169f5": "bandown",
}


def find_herdr() -> str | None:
    configured = os.environ.get("HERDR_BIN_PATH", "").strip()
    if configured and Path(configured).is_file() and os.access(configured, os.X_OK):
        return configured
    binary = shutil.which("herdr")
    if binary:
        return binary
    local = Path.home() / ".local" / "bin" / "herdr"
    return str(local) if local.is_file() and os.access(local, os.X_OK) else None


class Usage(NamedTuple):
    context_left: int | None
    five_used: int | None
    weekly_used: int | None

    def color(self) -> str:
        left = self.context_left if self.context_left is not None else 100
        used = max(self.five_used or 0, self.weekly_used or 0)
        if left < 15 or used > 90:
            return "r"
        if left < 30 or used > 70:
            return "y"
        return "g"


def parse_usage(tool: str, screen: str) -> Usage | None:
    text = " ".join(screen.splitlines()[-8:])

    def last(prefix: str) -> int | None:
        matches = re.findall(rf"\b{prefix}(\d+)%\s+left\b", text)
        return int(matches[-1]) if matches else None

    if tool == "agy":
        left = last("")
        return Usage(left, None, None) if left is not None else None
    context = last(r"Context\s+")
    five = last(r"5h\s+")
    weekly = last(r"weekly\s+")
    if context is None and five is None and weekly is None:
        return None
    return Usage(context, 100 - five if five is not None else None,
                 100 - weekly if weekly is not None else None)


def machine_label() -> str:
    override = os.environ.get("HERDR_MACHINE_LABEL", "").strip()
    if override:
        return override
    if sys.platform == "win32":
        return "Local"
    host = socket.gethostname()
    return _HOST_LABELS.get(hashlib.sha256(host.encode()).hexdigest(), host)


def _claim(pane: str, now: float) -> bool:
    path = autoupdate.state_dir() / f"agent-sidebar-{pane_driver.pane_key(pane)}"
    # SessionStart and the first model request can overlap.
    with exclusive_lock(f"{path.name}.lock") as acquired:
        if not acquired:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        assert_safe_write_target(path)
        with contextlib.suppress(FileNotFoundError, ValueError):
            if 0 <= now - float(path.read_text(encoding="utf-8")) < 15:
                return False
        path.write_text(str(now), encoding="utf-8")
        return True


def _report(tool: str, pane: str, cwd: Path, color: str) -> None:
    info = (pane_driver.call("pane", "get", pane) or {}).get("result", {}).get("pane") or {}
    agent = (pane_driver.call("agent", "get", pane) or {}).get("result", {}).get("agent") or {}
    name = (agent.get("name") or "").strip() or tool
    label = (info.get("label") or "").strip()
    if label and label.casefold() != name.casefold():
        name = f"{name} · {label}"
    title = (info.get("terminal_title_stripped") or "").strip()
    if not title or title.lower().endswith(".exe") or re.match(r"^\S+@\S+:", title):
        title = name or cwd.name
    title = f"{machine_label()} {title}"
    args = ["pane", "report-metadata", pane, "--source", "acg-sidebar",
            "--token", f"t_{color}={title[:80]}", "--token", f"n_{color}={name[:80]}"]
    for other in "gyr":
        if other != color:
            args.extend(["--clear-token", f"t_{other}", "--clear-token", f"n_{other}"])
    pane_driver.run(*args, "--clear-token", "ctx")


def _refresh(tool: str, payload: dict, now: float) -> None:
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    cwd = Path(payload.get("cwd") or ".")
    if tool == "codex":
        thread = payload.get("thread_id") or payload.get("session_id") or ""
        pane = pane_agents.resolve_codex_pane(
            thread, fallback_pane=pane, cwd=cwd if cwd.is_absolute() else None,
        )
    if not pane or not _claim(pane, now):
        return
    code, screen, _ = pane_driver.run("pane", "read", pane)
    if code == 0 and (usage := parse_usage(tool, screen)):
        _report(tool, pane, cwd, usage.color())


def run_hook(args: list[str], *, now: float | None = None) -> int:
    with contextlib.suppress(Exception):
        if args not in (["codex"], ["agy"]):
            return 0
        payload = json.loads(getattr(sys.stdin, "buffer", sys.stdin).read(MAX_INPUT))
        binary = find_herdr()
        if binary and isinstance(payload, dict):
            with pane_driver.hook_session(binary):
                _refresh(args[0], payload, time.time() if now is None else now)
    return 0
