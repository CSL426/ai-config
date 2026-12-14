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


_LEFT = r"(\d+)(?:\.\d+)?\s*%\s+left\b"


def parse_usage(tool: str, screen: str) -> Usage | None:
    lines = [line.strip() for line in screen.splitlines() if line.strip()][-8:]
    if tool == "agy":
        matches = re.findall(r"\b" + _LEFT, " ".join(lines))
        return Usage(int(matches[-1]), None, None) if matches else None

    # A conversation can quote quota numbers. Start at the last context field
    # and keep wrapped paths and branch names until the next field separator.
    for index in reversed(range(len(lines))):
        if match := re.search(r"\bContext\b", lines[index]):
            text = lines[index][match.start():]
            break
    else:
        return None
    for line in lines[index + 1:]:
        if line.startswith("·") or text.endswith(("·", "%")) or re.search(r"\b(?:Context|5h|weekly)$", text):
            text += " " + line
        elif not text.endswith("% left"):
            text += line
        else:
            break
    context = re.match(r"Context\s+" + _LEFT, text)
    if not context:
        return None

    def used(field: str) -> int | None:
        match = re.search(rf"(?:·|%\s+left)\s*{field}\s+" + _LEFT, text)
        return 100 - int(match[1]) if match else None

    return Usage(int(context[1]), used("5h"), used("weekly"))


def machine_label() -> str:
    override = os.environ.get("HERDR_MACHINE_LABEL", "").strip()
    if override:
        return override
    if sys.platform == "win32":
        return "Local"
    host = socket.gethostname()
    return _HOST_LABELS.get(hashlib.sha256(host.encode()).hexdigest(), host)


def _recent(path: Path, now: float) -> bool:
    assert_safe_write_target(path)
    with contextlib.suppress(FileNotFoundError, ValueError):
        return 0 <= now - float(path.read_text(encoding="utf-8")) < 15
    return False


def _report(tool: str, pane: str, color: str) -> bool:
    info = (pane_driver.call("pane", "get", pane) or {}).get("result", {}).get("pane")
    if not isinstance(info, dict) or not info:
        return False
    # agent() returns None only for agent_not_found and raises on transport errors.
    agent = pane_driver.agent(pane)
    if agent is not None and not agent:
        return False
    name = ((agent or {}).get("name") or "").strip() or tool
    label = (info.get("label") or "").strip()
    if label and label.casefold() != name.casefold():
        name = f"{name} · {label}"
    title = (info.get("terminal_title_stripped") or "").strip()
    if not title or title.lower().endswith(".exe") or re.match(r"^\S+@\S+:", title):
        title = name
    title = f"{machine_label()} {title}"
    args = ["pane", "report-metadata", pane, "--source", "acg-sidebar",
            "--token", f"t_{color}={title[:80]}", "--token", f"n_{color}={name[:80]}"]
    for other in "gyr":
        if other != color:
            args.extend(["--clear-token", f"t_{other}", "--clear-token", f"n_{other}"])
    code, _, _ = pane_driver.run(*args, "--clear-token", "ctx")
    return code == 0


def _refresh(tool: str, payload: dict, now: float) -> None:
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    thread = (payload.get("thread_id") or payload.get("session_id") or "").strip() if tool == "codex" else ""
    identity = thread if tool == "codex" else pane
    if not identity:
        return

    # Neither resolving the Codex pane nor discovering the default socket is free.
    # The early check only skips work and never chooses the pane to write to.
    state = autoupdate.state_dir()
    server = os.environ.get("HERDR_SOCKET_PATH") or os.environ.get("HERDR_SESSION", "")
    key = hashlib.sha256(f"{server}\0{tool}\0{identity}".encode()).hexdigest()
    early = state / f"agent-sidebar-event-{key}"
    if _recent(early, now):
        return
    if tool == "codex":
        cwd = Path(payload.get("cwd") or ".")
        pane = pane_agents.resolve_codex_pane(
            thread, fallback_pane=pane, cwd=cwd if cwd.is_absolute() else None, require_unique=True,
        )
    if not pane:
        return
    path = state / f"agent-sidebar-{pane_driver.pane_key(pane)}"
    # Keep concurrent events out until the report succeeds. A blank startup
    # screen or failed lookup must not delay the first useful refresh.
    with exclusive_lock(f"{path.name}.lock") as acquired:
        if not acquired or _recent(path, now):
            return
        code, screen, _ = pane_driver.run("pane", "read", pane)
        if code != 0 or not (usage := parse_usage(tool, screen)):
            return
        if _report(tool, pane, usage.color()):
            state.mkdir(parents=True, exist_ok=True)
            for stamp in (path, early):
                assert_safe_write_target(stamp)
                stamp.write_text(str(now), encoding="utf-8")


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
