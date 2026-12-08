"""Ask a codex account which rate-limit reset coupons it holds.

Neither the rollouts nor any file codex keeps on disk carries them; only
the app-server's account/rateLimits/read does, by asking the backend. This
only reads. Redeeming one (account/rateLimitResetCredit/consume) is never
called: that is the user's decision, not a keepalive's.
"""

import contextlib
import json
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import keepalive_limits, keepalive_settings
from .subproc import UTF8

TIMEOUT = 30.0


def _reader(stream, lines: "queue.Queue") -> None:
    try:
        for line in stream:
            lines.put(line)
    except (OSError, ValueError):
        pass
    finally:
        lines.put(None)


def _terminate_tree(child: "subprocess.Popen[str]") -> None:
    """Terminate the child and any grandchildren it spawned."""
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(child.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    else:
        killpg = getattr(os, "killpg", None)
        sigkill = getattr(signal, "SIGKILL", None)
        if killpg is not None and sigkill is not None:
            with contextlib.suppress(OSError):
                killpg(child.pid, sigkill)
    with contextlib.suppress(OSError):
        child.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(timeout=5.0)


def read_result(home: Path, timeout: float = TIMEOUT) -> "dict | None":
    """The account/rateLimits/read result for one codex home, or None on any failure."""
    argv = [keepalive_settings.tool_binary("codex"), "app-server"]
    env = {**os.environ, "CODEX_HOME": str(home)}
    try:
        if os.name == "nt":
            flags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            child = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, **UTF8, env=env, creationflags=flags,
            )
        else:
            child = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, **UTF8, env=env, start_new_session=True,
            )
    except OSError:
        return None
    lines: queue.Queue = queue.Queue()
    reader = threading.Thread(target=_reader, args=(child.stdout, lines), daemon=True)
    reader.start()
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        requests = (
            {"id": 1, "method": "initialize",
             "params": {"clientInfo": {"name": "acg-keepalive", "version": "0"}}},
            {"method": "initialized"},
            {"id": 2, "method": "account/rateLimits/read"},
        )
        assert child.stdin is not None
        child.stdin.write("".join(json.dumps(request) + "\n" for request in requests))
        child.stdin.flush()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                return None
            if line is None:
                return None
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == 2:
                result = message.get("result")
                return result if isinstance(result, dict) else None
    except OSError:
        return None
    finally:
        if child.stdin is not None:
            with contextlib.suppress(OSError):
                child.stdin.close()
        _terminate_tree(child)
        reader.join(timeout=1.0)
        if child.stdout is not None:
            with contextlib.suppress(OSError):
                child.stdout.close()


def record(home: Path) -> "str | None":
    """Keep this account's coupon expiries; the reason when it could not, else None."""
    result = read_result(home)
    if result is None:
        return "reset coupons not recorded: codex app-server gave no rate limits"
    keepalive_limits.remember_credits(home.name, keepalive_limits.parse_reset_credits(result))
    return None
