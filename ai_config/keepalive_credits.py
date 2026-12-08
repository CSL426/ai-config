"""Ask a codex account which rate-limit reset coupons it holds.

Neither the rollouts nor any file codex keeps on disk carries them; only
the app-server's account/rateLimits/read does, by asking the backend. This
only reads. Redeeming one (account/rateLimitResetCredit/consume) is never
called: that is the user's decision, not a keepalive's.
"""

import json
import os
import queue
import subprocess
import threading
from pathlib import Path

from . import keepalive_limits, keepalive_settings
from .subproc import UTF8

TIMEOUT = 30.0


def _reader(stream, lines: "queue.Queue") -> None:
    for line in stream:
        lines.put(line)
    lines.put(None)


def read_result(home: Path, timeout: float = TIMEOUT) -> "dict | None":
    """The account/rateLimits/read result for one codex home, or None on any failure."""
    argv = [keepalive_settings.tool_binary("codex"), "app-server"]
    env = {**os.environ, "CODEX_HOME": str(home)}
    try:
        child = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, **UTF8, env=env,
        )
    except OSError:
        return None
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_reader, args=(child.stdout, lines), daemon=True).start()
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
            try:
                line = lines.get(timeout=timeout)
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
        child.kill()
        child.wait()


def record(home: Path) -> "str | None":
    """Keep this account's coupon expiries; the reason when it could not, else None."""
    result = read_result(home)
    if result is None:
        return "reset coupons not recorded: codex app-server gave no rate limits"
    keepalive_limits.remember_credits(home.name, keepalive_limits.parse_reset_credits(result))
    return None
