"""Auto-enable Claude Code Remote Control inside herdr panes when opted in.

When herdr restores panes after a reboot (`resume_agents_on_restore`), it
resumes Claude without `--rc`, so restored sessions disappear from the phone
app. Claude's own `remoteControlAtStartup` lives inside `~/.claude.json`, which
Claude rewrites continuously while running, so acg does not touch that file.

Instead, the user opts in via `claude/remote-control.json` in the data repo
(`{"remote_control": "always"}`, off by default; toggled with `acg agents rc`).
On Claude's `SessionStart` hook inside a herdr pane, if the session record has
no `bridgeSessionId`, acg schedules a detached worker through `pane_driver`
that waits for the turn to settle and the input box to be empty, types
`/remote-control`, and verifies `remote-control is active` appears on screen.
`acg agents restart` also passes `--rc` unconditionally when this setting is on.
"""

import contextlib
import json
import os
import re
import time
from pathlib import Path

from . import memory_paths, pane_agents, pane_driver, paths, session_naming

SETTINGS_FILE = Path("claude") / "remote-control.json"
ALWAYS = "always"
OFF = "off"
COMMAND = "__rc-autostart"
RC_COMMAND = "/remote-control"
RC_ACTIVE_MARKER = "remote-control is active"
RC_TIMEOUT = 20.0
POLL_SECONDS = 1.0
_RC_FLAGS = frozenset({"--rc", "--remote-control"})


def settings_path(data_dir: "Path | None" = None) -> Path:
    root = data_dir if data_dir is not None else paths.SCRIPT_DIR
    return root / SETTINGS_FILE


def enabled(data_dir: "Path | None" = None) -> bool:
    """Whether `remote_control: always` is enabled in the data repository (default off)."""
    path = settings_path(data_dir)
    try:
        memory_paths.assert_plain_path(path, directory=False)
        if not path.is_file():
            return False
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, RuntimeError, ValueError):
        return False
    return isinstance(raw, dict) and raw.get("remote_control") == ALWAYS


def set_enabled(value: bool, data_dir: "Path | None" = None) -> bool:
    """Persist `remote_control` (`always` or `off`) in the data repository."""
    root = data_dir if data_dir is not None else paths.SCRIPT_DIR
    claude_dir = root / "claude"
    if not claude_dir.is_dir():
        raise RuntimeError(f"找不到資料 repo 的 claude 目錄：{claude_dir}，請先執行 setup 或 init claude")
    path = settings_path(root)
    memory_paths.assert_plain_path(path, directory=False)
    document: dict[str, object] = {}
    if path.is_file():
        loaded = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            raise TypeError(f"{path} 格式不正確，必須是 JSON 物件")
        document = loaded
    document["remote_control"] = ALWAYS if value else OFF
    memory_paths._write_text_atomic(
        path, json.dumps(document, ensure_ascii=False, indent=2) + "\n",
    )
    return bool(value)


def _cmdline_has_rc(pid: "int | None", *, proc_root: Path = pane_agents.PROC_ROOT) -> bool:
    if pid is None or pid <= 0 or not pane_agents._is_proc_available(proc_root):
        return False
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return False
    args = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    return any(arg in _RC_FLAGS for arg in args)


def _attempt_path(pane: str) -> Path:
    from .autoupdate import state_dir

    tag = pane_driver._digest(pane_driver._where(""), pane)[:12]
    safe = re.sub(r"[^A-Za-z0-9]", "_", pane)
    return state_dir() / f"rc-autostart-{safe}-{tag}.json"


def _already_attempted(pane: str, instance: str) -> bool:
    try:
        raw = json.loads(_attempt_path(pane).read_text(encoding="utf-8"))
    except (OSError, ValueError, pane_driver.PaneError):
        return False
    return isinstance(raw, dict) and raw.get("instance") == instance


def _record_attempt(pane: str, instance: str) -> None:
    try:
        path = _attempt_path(pane)
        memory_paths._write_text_atomic(path, json.dumps({"instance": instance}) + "\n")
    except (OSError, RuntimeError, pane_driver.PaneError):
        pass


def _clear_attempt(pane: str, instance: str) -> None:
    with contextlib.suppress(OSError, ValueError, pane_driver.PaneError):
        path = _attempt_path(pane)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("instance") == instance:
            path.unlink(missing_ok=True)


def _session_record(pane: str, session_id: str) -> "tuple[int | None, dict, bool]":
    """Return `(pid, record, foreign)` for this pane's Claude session.

    `foreign` is True when the hook's `session_id` belongs to a different Claude
    process than the interactive one owning `pane` (e.g. a child `claude -p`).
    """
    pid = pane_agents.pane_pid(pane, pane_agents.CLAUDE)
    if pid is not None:
        record = pane_agents.claude_session_record(pid)
        recorded_id = str(record.get("sessionId") or "").strip()
        if recorded_id and recorded_id != session_id:
            return pid, {}, True
        if record:
            return pid, record, False
    return pid, session_naming.record_of(session_id), False


def maybe_schedule(value: dict, *, data_dir: "Path | None" = None) -> str:
    """From Claude's SessionStart hook: schedule `/remote-control` once per pane instance.

    Returns the scheduled pane id, or '' when skipped or not applicable.
    """
    if not enabled(data_dir):
        return ""
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    session_id = str(value.get("session_id") or "").strip()
    if not pane or not session_id:
        return ""
    pid, record, foreign = _session_record(pane, session_id)
    if foreign or _cmdline_has_rc(pid):
        return ""
    if record:
        if record.get("kind", "interactive") != "interactive":
            return ""
        if record.get("entrypoint", "cli") != "cli":
            return ""
        if str(record.get("bridgeSessionId") or "").strip():
            return ""
    try:
        agent = pane_driver.agent(pane)
    except pane_driver.PaneError:
        return ""
    if agent is None or agent.get("agent") != pane_agents.CLAUDE.name:
        return ""
    if pid is not None:
        instance = f"pid:{pid}"
    else:
        terminal = str(agent.get("terminal_id") or "").strip()
        if not terminal:
            with contextlib.suppress(pane_driver.PaneError):
                terminal = str(pane_driver.pane_info(pane).get("terminal_id") or "").strip()
        source = str(value.get("source") or "").strip()
        if terminal:
            instance = f"terminal:{terminal}:session:{session_id}"
        elif source:
            instance = f"session:{session_id}:source:{source}"
        else:
            instance = f"session:{session_id}"
    if _already_attempted(pane, instance):
        return ""
    try:
        pane_driver.claim_schedule(pane)
    except pane_driver.PaneError:
        return ""
    _record_attempt(pane, instance)
    try:
        return pane_driver.spawn_detached([COMMAND, pane, session_id, str(pid or 0)], pane)
    except pane_driver.PaneError:
        _clear_attempt(pane, instance)
        return ""


def _screen_has_rc(pane: str) -> bool:
    from . import messaging

    shown = pane_driver.text("pane", "read", "--source", "visible", "--format", "ansi", pane)
    return RC_ACTIVE_MARKER in messaging._strip_ansi(shown).lower()


def _wait_rc_active(pane: str, timeout: float = RC_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        with contextlib.suppress(pane_driver.HerdrUnavailable):
            if _screen_has_rc(pane):
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def enable_rc_now(pane: str, session: str, expected_pid: "int | None" = None) -> None:
    """Detached worker: wait for the turn to settle, type `/remote-control`, verify active."""
    from . import handoff_restart as hr

    hr._wait_stopped(pane, hr.TURN_LIMIT)
    with pane_driver.pane_lock(pane):
        agent = pane_driver.agent(pane)
        if agent is None or agent.get("agent") != pane_agents.CLAUDE.name:
            return
        pid = pane_agents.pane_pid(pane, pane_agents.CLAUDE)
        if expected_pid is not None and pid is not None and pid != expected_pid:
            return
        current = pane_driver.current_session(pane, agent, pane_agents.CLAUDE, pid)
        if current and not pane_driver._same(current, session, pane_agents.CLAUDE.name):
            return
        record = (
            pane_agents.claude_session_record(pid)
            if pid is not None
            else session_naming.record_of(session)
        )
        if str(record.get("bridgeSessionId") or "").strip():
            return
        if _screen_has_rc(pane):
            return
        pane_driver.type_into_agent(
            pane, pane_agents.CLAUDE, session, RC_COMMAND, pid=pid,
        )
        if not _wait_rc_active(pane, timeout=RC_TIMEOUT):
            raise pane_driver.PaneError(
                f"窗格 {pane} 送出 {RC_COMMAND} 後，{int(RC_TIMEOUT)} 秒內畫面未出現 {RC_ACTIVE_MARKER!r}"
            )


def run_detached(args: list[str]) -> int:
    if len(args) != 3 or not args[0] or not args[1]:
        return 1
    pane, session, pid_text = args
    try:
        raw_pid = int(pid_text)
    except ValueError:
        return 1
    expected_pid = raw_pid if raw_pid > 0 else None
    from . import handoff_restart as hr

    try:
        enable_rc_now(pane, session, expected_pid=expected_pid)
    except pane_driver.PaneError as exc:
        hr.report_failure(COMMAND, str(exc))
        return 1
    finally:
        pane_driver.release_schedule(pane)
    return 0
