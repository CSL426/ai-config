"""Inspect and safely restart stale Claude, Codex, and agy sessions in herdr panes.

Listing (`list_pane_agents`) is strictly read-only and never types into panes.
Restarting (`restart_pane` / `restart_panes`) only touches panes that are idle
for `QUIET_POLLS` consecutive readings with an empty input box; working,
blocked, or draft-holding panes are skipped and reported. The pane hosting this
acg process (`HERDR_PANE_ID`) is never exited in the foreground — it is handed
to a detached `__agents-restart` child so `/exit` cannot kill the caller.
"""

import contextlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import handoff_restart as hr
from . import messaging, pane_agents

COMMAND = "__agents-restart"
QUIET_POLLS = pane_agents.QUIET_POLLS
IDLE_CHECK_DELAY = 1.0
POLL_SECONDS = 2.0
EXIT_TIMEOUT = 60.0
RESUME_TIMEOUT = 90.0
RC_TIMEOUT = 15.0
TURN_LIMIT = hr.TURN_LIMIT
_LOCK_STALE = TURN_LIMIT + 4 * RESUME_TIMEOUT
_RC_ACTIVE_MARKER = "remote-control is active"
_STOPPED = hr._STOPPED
_HERDR_AGENT_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class PaneAgent:
    pane: str
    name: str
    kind: pane_agents.Kind
    session_id: str
    pid: "int | None"
    running_version: str
    installed_version: str
    stale: "bool | None"
    status: str
    running_exe: str = ""
    installed_exe: str = ""


@dataclass(frozen=True)
class RestartOutcome:
    pane: str
    kind: str
    status: str   # "restarted" | "scheduled" | "dry_run" | "skipped" | "failed"
    detail: str


# ─── failure log for SessionStart reminders ───────────────────


def failures_path() -> Path:
    from .autoupdate import state_dir

    return state_dir() / "agents-restart-failures.json"


def failures() -> dict[str, dict[str, str]]:
    """Pending pane-restart failures remembered for the next SessionStart."""
    try:
        raw = json.loads(failures_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for pane, entry in raw.items():
        if isinstance(pane, str) and isinstance(entry, dict):
            out[pane] = {
                "when": str(entry.get("when", "")),
                "kind": str(entry.get("kind", "")),
                "reason": str(entry.get("reason", "")),
            }
    return out


def _save_failures(records: dict[str, dict[str, str]]) -> None:
    path = failures_path()
    if not records:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


def record_failure(pane: str, kind: str, reason: str) -> None:
    records = failures()
    records[pane] = {
        "when": datetime.now(UTC).isoformat(),
        "kind": kind,
        "reason": reason[:300],
    }
    _save_failures(records)


def clear_failure(pane: str) -> None:
    records = failures()
    if pane in records:
        del records[pane]
        _save_failures(records)


# ─── herdr queries ────────────────────────────────────────────


def _pane_labels() -> dict[str, str]:
    listed = messaging._herdr("pane", "list", timeout=10.0)
    panes = (listed or {}).get("result", {}).get("panes")
    if not isinstance(panes, list):
        return {}
    labels: dict[str, str] = {}
    for item in panes:
        if not isinstance(item, dict):
            continue
        pane_id = str(item.get("pane_id") or "")
        label = str(item.get("label") or "").strip()
        if pane_id and label:
            labels[pane_id] = label
    return labels


def _list_herdr_agents() -> "list[dict] | None":
    listed = messaging._herdr("agent", "list", timeout=10.0)
    if listed is None or "error" in listed:
        return None
    agents = listed.get("result", {}).get("agents")
    return [a for a in agents if isinstance(a, dict)] if isinstance(agents, list) else []


def list_pane_agents() -> "list[PaneAgent] | None":
    """Read-only inventory of supported agents in local herdr panes; None if herdr unreachable."""
    raw_agents = _list_herdr_agents()
    if raw_agents is None:
        return None
    labels = _pane_labels()
    inst_versions: dict[str, str] = {}
    inst_exes: dict[str, str] = {}
    items: list[PaneAgent] = []
    for agent in raw_agents:
        pane_id = str(agent.get("pane_id") or "")
        kind = pane_agents.get_kind(str(agent.get("agent") or ""))
        if not pane_id or kind is None:
            continue
        if kind.name not in inst_versions:
            inst_versions[kind.name] = pane_agents.installed_version(kind)
            inst_exes[kind.name] = pane_agents.installed_exe(kind)
        pid = pane_agents.pane_pid(pane_id, kind)
        sid = pane_agents.session_id(agent, pid)
        if kind == pane_agents.CODEX and sid:
            # 共用 app-server 的 Codex integration hook 會把別格的 thread 串到這格：
            # rollout 的 session_meta.cwd 與窗格 cwd 不符（或讀不到）就標為 ?，絕不誤信
            matched, _rcwd, _pcwd = pane_agents.verify_codex_session_cwd(sid, agent, pid)
            if not matched:
                sid = "?"
        run_ver = pane_agents.running_version(kind, pid)
        run_exe = pane_agents.running_exe(pid)
        inst_ver = inst_versions[kind.name]
        inst_exe = inst_exes[kind.name]
        is_stale = pane_agents.stale(
            run_ver, inst_ver, running_exe=run_exe, installed_exe=inst_exe,
        )
        name = labels.get(pane_id) or str(agent.get("name") or "")
        items.append(PaneAgent(
            pane=pane_id,
            name=name,
            kind=kind,
            session_id=sid,
            pid=pid,
            running_version=run_ver,
            installed_version=inst_ver,
            stale=is_stale,
            status=str(agent.get("agent_status") or ""),
            running_exe=run_exe,
            installed_exe=inst_exe,
        ))
    return items


# ─── detached self-restart ────────────────────────────────────


def _lock_path(pane: str) -> Path:
    from .autoupdate import state_dir

    return state_dir() / f"agents-restart-{re.sub(r'[^A-Za-z0-9]', '_', pane)}.lock"


def _take_lock(pane: str) -> None:
    path = _lock_path(pane)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        if time.time() - path.stat().st_mtime > _LOCK_STALE:
            path.unlink(missing_ok=True)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError as exc:
        raise hr.RestartError(f"窗格 {pane} 已經排了一次背景重開,還沒做完") from exc


def _spawn_detached(args: list[str], pane: str) -> str:
    environment = dict(os.environ)
    if getattr(sys, "frozen", False):
        command, cwd = [sys.executable, *args], os.path.expanduser("~")
        environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    else:
        command = [sys.executable, "-m", "ai_config", *args]
        cwd = str(Path(__file__).resolve().parent.parent)
    kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        "cwd": cwd,
        "env": environment,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(command, **kwargs)
    except OSError as exc:
        _lock_path(pane).unlink(missing_ok=True)
        raise hr.RestartError(f"沒辦法啟動背景重開程序:{exc}") from exc
    return pane


def _current_self_pane() -> str:
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    env_sock = os.environ.get("HERDR_SOCKET_PATH", "").strip()
    if env_sock:
        active_sock = messaging._herdr_socket()
        if active_sock and os.path.normpath(env_sock) != os.path.normpath(active_sock):
            return ""
    codex_thread = pane_agents.codex_env_session()
    if codex_thread:
        return pane_agents.resolve_codex_pane(codex_thread, fallback_pane=pane)
    return pane


def _valid_agent_name(agent: dict) -> str:
    """Return herdr's agent name when valid for `herdr agent rename`, else ''."""
    raw = str(agent.get("name") or "").strip()
    return raw if _HERDR_AGENT_NAME.fullmatch(raw) else ""


def _restore_agent_name(pane: str, name: str) -> None:
    """Restore herdr's agent name after restart (herdr clears it when the agent exits)."""
    if not name or not _HERDR_AGENT_NAME.fullmatch(name):
        return
    current = hr._agent(pane)
    if current.get("name") == name:
        return
    answer = messaging._herdr("agent", "rename", pane, name, timeout=10.0)
    if not isinstance(answer, dict) or answer.get("error"):
        hr.report_failure(
            "agents-restart",
            f"窗格 {pane} 已重開，但還原 herdr agent 名稱 {name!r} 失敗",
            notify=False,
        )


def schedule_self_restart(pane: str) -> str:
    """Schedule a detached restart for the pane hosting this acg process."""
    _take_lock(pane)
    return _spawn_detached([COMMAND, pane], pane)


# ─── restart execution ────────────────────────────────────────


def _process_info(pane: str) -> dict:
    """Return herdr's pane process-info record, or {} when unavailable."""
    got = messaging._herdr("pane", "process-info", "--pane", pane, timeout=10.0)
    info = (got or {}).get("result", {}).get("process_info")
    return info if isinstance(info, dict) else {}


def _shell_is_ready(pane: str, old_pid: "int | None" = None) -> bool:
    """Whether the pane's shell is back in the foreground (or process-info is unavailable)."""
    info = _process_info(pane)
    shell = info.get("shell_pid")
    if not shell:
        return True
    if shell != info.get("foreground_process_group_id"):
        return False
    if old_pid is None:
        return True
    fg = info.get("foreground_processes")
    if not isinstance(fg, list):
        return True
    return all(
        not (isinstance(proc, dict) and proc.get("pid") == old_pid)
        for proc in fg
    )


def _check_quiet_idle(pane: str, *, wait_for_idle: bool) -> "tuple[dict | None, str]":
    """Verify `QUIET_POLLS` consecutive stopped (idle/done) readings; returns (agent, reason)."""
    if wait_for_idle:
        deadline = time.monotonic() + TURN_LIMIT
        quiet = 0
        while True:
            agent = hr._agent(pane)
            if not agent:
                return None, "窗格裡沒有 agent"
            status = str(agent.get("agent_status") or "")
            if status == "blocked":
                return None, "停在確認或問題畫面（blocked）"
            if status in _STOPPED:
                quiet += 1
                if quiet >= QUIET_POLLS:
                    return agent, ""
            else:
                quiet = 0
            if time.monotonic() >= deadline:
                return None, f"等了 {int(TURN_LIMIT)} 秒還沒進入閒置"
            time.sleep(POLL_SECONDS)

    agent: dict = {}
    for attempt in range(QUIET_POLLS):
        agent = hr._agent(pane)
        if not agent:
            return None, "窗格裡沒有 agent"
        status = str(agent.get("agent_status") or "")
        if status == "working":
            return None, "正在忙（working）"
        if status == "blocked":
            return None, "停在確認或問題畫面（blocked）"
        if status not in _STOPPED:
            return None, f"目前狀態為 {status or '未知'}（非閒置）"
        if attempt + 1 < QUIET_POLLS:
            time.sleep(IDLE_CHECK_DELAY)
    return agent, ""


def _wait_for_exit(
    pane: str,
    *,
    old_pid: "int | None" = None,
    timeout: float = EXIT_TIMEOUT,
) -> bool:
    """Wait until the agent exits back to the shell (no active agent in herdr, shell foreground)."""
    deadline = time.monotonic() + timeout
    while True:
        agent = hr._agent(pane)
        if not agent and _shell_is_ready(pane, old_pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def _wait_for_resumed_idle(
    pane: str, kind: pane_agents.Kind, timeout: float = RESUME_TIMEOUT,
) -> "tuple[dict | None, str]":
    """Wait for the resumed `kind` agent to settle into `QUIET_POLLS` stopped (idle/done) polls."""
    deadline = time.monotonic() + timeout
    quiet = 0
    while True:
        agent = hr._agent(pane)
        if agent and agent.get("agent") == kind.name:
            status = str(agent.get("agent_status") or "")
            if status == "blocked":
                return None, "重開後停在確認或問題畫面（blocked）"
            if status in _STOPPED:
                quiet += 1
                if quiet >= QUIET_POLLS:
                    return agent, ""
            else:
                quiet = 0
        else:
            quiet = 0
        if time.monotonic() >= deadline:
            return None, f"重開後 {int(timeout)} 秒內沒有回到閒置"
        time.sleep(POLL_SECONDS)


def _verify_claude_rc(pane: str, old_bridge: str, timeout: float = RC_TIMEOUT) -> str:
    """Verify new Claude RC keeps `old_bridge` and displays `remote-control is active`."""
    deadline = time.monotonic() + timeout
    while True:
        pid = pane_agents.pane_pid(pane, pane_agents.CLAUDE)
        record = pane_agents.claude_session_record(pid)
        new_bridge = str(record.get("bridgeSessionId") or "").strip()
        screen = messaging._herdr_text(
            "pane", "read", "--source", "visible", "--format", "ansi", pane,
        )
        plain = messaging._strip_ansi(screen).lower()
        has_banner = _RC_ACTIVE_MARKER in plain
        if new_bridge == old_bridge and has_banner:
            return ""
        if time.monotonic() >= deadline:
            reasons: list[str] = []
            if new_bridge != old_bridge:
                reasons.append(
                    f"bridgeSessionId 不符（預期 {old_bridge}，實際 {new_bridge or '無'}）"
                )
            if not has_banner:
                reasons.append(f"畫面未出現 {_RC_ACTIVE_MARKER!r}")
            return "；".join(reasons)
        time.sleep(POLL_SECONDS)


def _codex_cwd_mismatch_reason(session: str, rollout_cwd: str, target_cwd: str) -> str:
    if rollout_cwd and target_cwd:
        return (
            f"Codex session {session} 的 rollout 目錄（{rollout_cwd}）"
            f"與窗格目錄（{target_cwd}）不符，拒絕重開"
        )
    if not rollout_cwd:
        return f"找不到 Codex session {session} 的 rollout session_meta.cwd，無法驗證目錄，拒絕重開"
    return f"無法讀取窗格目錄，無法驗證 Codex session {session}，拒絕重開"


def _attempt_resume_and_verify(
    pane: str,
    kind: pane_agents.Kind,
    old_session: str,
    old_bridge: str,
    resume_cmd: str,
) -> str:
    """Run one resume + verification cycle; returns '' on success or an error reason."""
    # 重試前若窗格裡已有 agent，先送 exit 回到 shell 再打 resume
    existing = hr._agent(pane)
    if existing:
        existing_pid = pane_agents.pane_pid(pane, kind)
        try:
            hr._type(pane, kind.exit_command)
        except hr.RestartError as exc:
            return str(exc)
        if not _wait_for_exit(pane, old_pid=existing_pid):
            return f"重試前打了 {kind.exit_command}，但 agent 沒有離開"

    try:
        hr._type(pane, resume_cmd)
    except hr.RestartError as exc:
        return str(exc)

    resumed, err = _wait_for_resumed_idle(pane, kind)
    if resumed is None:
        return err

    new_pid = pane_agents.pane_pid(pane, kind)
    new_session = pane_agents.session_id(resumed, new_pid)
    if kind == pane_agents.CODEX and new_session:
        matched, _rcwd, _pcwd = pane_agents.verify_codex_session_cwd(new_session, resumed, new_pid)
        if not matched:
            new_session = ""
    if not new_session and kind == pane_agents.CODEX:
        try:
            new_session = hr._codex_status_session(pane)
        except hr.RestartError as exc:
            return str(exc)
    if new_session != old_session:
        return f"重開後 session id 不符（預期 {old_session}，實際 {new_session or '無'}）"

    if kind == pane_agents.CLAUDE and old_bridge:
        rc_err = _verify_claude_rc(pane, old_bridge)
        if rc_err:
            return rc_err

    settled = hr._agent(pane)
    if not settled or str(settled.get("agent_status") or "") not in _STOPPED:
        return f"重開驗證後狀態未停在閒置（目前為 {settled.get('agent_status') if settled else '無'}）"
    return ""


def _ensure_not_bare_shell(pane: str, resume_cmd: str) -> None:
    """Never leave a bare shell behind after a failed restart."""
    now = hr._agent(pane)
    if not now:
        with contextlib.suppress(hr.RestartError):
            hr._type(pane, resume_cmd)


def restart_pane(
    pane: str,
    *,
    dry_run: bool = False,
    wait_for_idle: bool = False,
    allow_self: bool = False,
) -> RestartOutcome:
    """Safely restart one herdr pane agent in place while preserving its session."""
    if not allow_self and not dry_run and pane == _current_self_pane():
        try:
            schedule_self_restart(pane)
        except hr.RestartError as exc:
            return RestartOutcome(pane, "", "failed", str(exc))
        return RestartOutcome(
            pane, "", "scheduled", "目前所在窗格，已排入背景於這一輪結束後重開",
        )

    agent, skip_reason = _check_quiet_idle(pane, wait_for_idle=wait_for_idle)
    if agent is None:
        return RestartOutcome(pane, "", "skipped", skip_reason)

    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind is None:
        return RestartOutcome(
            pane, str(agent.get("agent") or ""), "skipped",
            "不是支援的 agent（僅支援 claude/codex/agy）",
        )

    screen = messaging._herdr_text("pane", "read", "--source", "visible", "--format", "ansi", pane)
    if not screen.strip():
        return RestartOutcome(pane, kind.name, "skipped", "讀不到窗格畫面，無法確認輸入框空白")
    if not pane_agents.input_empty(screen, kind):
        return RestartOutcome(pane, kind.name, "skipped", "輸入框有草稿或找不到輸入框")

    old_agent_name = _valid_agent_name(agent)
    pid = pane_agents.pane_pid(pane, kind)
    raw_session = pane_agents.session_id(agent, pid)
    old_session = raw_session
    codex_herdr_unverified = False
    if kind == pane_agents.CODEX and raw_session:
        matched, _rcwd, _pcwd = pane_agents.verify_codex_session_cwd(raw_session, agent, pid)
        if not matched:
            old_session = ""
            codex_herdr_unverified = True
    if not old_session and kind == pane_agents.CODEX and not dry_run:
        try:
            probed = hr._codex_status_session(pane)
        except hr.RestartError as exc:
            return RestartOutcome(pane, kind.name, "skipped", str(exc))
        if probed:
            matched, rcwd, pcwd = pane_agents.verify_codex_session_cwd(probed, agent, pid)
            if not matched:
                return RestartOutcome(
                    pane, kind.name, "skipped",
                    _codex_cwd_mismatch_reason(probed, rcwd, pcwd),
                )
            old_session = probed

    old_bridge = ""
    if kind == pane_agents.CLAUDE:
        old_bridge = str(pane_agents.claude_session_record(pid).get("bridgeSessionId") or "").strip()

    if dry_run:
        if old_session:
            if kind == pane_agents.CODEX:
                cenv = pane_agents.codex_env(pid)
                preview = kind.resume_command(
                    old_session,
                    home=cenv.get("CODEX_HOME", ""),
                    sqlite_home=cenv.get("CODEX_SQLITE_HOME", ""),
                )
            elif kind == pane_agents.CLAUDE:
                preview = kind.resume_command(old_session, rc=bool(old_bridge))
            else:
                preview = kind.resume_command(old_session)
            return RestartOutcome(pane, kind.name, "dry_run", f"將重開：{preview}")
        if kind == pane_agents.CODEX:
            if codex_herdr_unverified:
                return RestartOutcome(
                    pane, kind.name, "dry_run",
                    f"herdr 回報的 session {raw_session} 與窗格目錄不符，"
                    "執行時將改用 /status 讀取並驗證目錄後再 resume",
                )
            return RestartOutcome(
                pane, kind.name, "dry_run",
                "將重開（執行時先以 /status 取得 session id 並驗證目錄後再 resume）",
            )
        return RestartOutcome(pane, kind.name, "skipped", "讀不到 session id，無法安全重開")

    if not old_session:
        return RestartOutcome(pane, kind.name, "skipped", "讀不到 session id，無法安全重開")

    if kind == pane_agents.CODEX:
        cenv = pane_agents.codex_env(pid)
        resume_cmd = kind.resume_command(
            old_session,
            home=cenv.get("CODEX_HOME", ""),
            sqlite_home=cenv.get("CODEX_SQLITE_HOME", ""),
        )
    elif kind == pane_agents.CLAUDE:
        resume_cmd = kind.resume_command(old_session, rc=bool(old_bridge))
    else:
        resume_cmd = kind.resume_command(old_session)

    # 再確認一次輸入框仍空（避免讀取 /status 期間使用者打字）
    screen_now = messaging._herdr_text(
        "pane", "read", "--source", "visible", "--format", "ansi", pane,
    )
    if not screen_now.strip() or not pane_agents.input_empty(screen_now, kind):
        return RestartOutcome(pane, kind.name, "skipped", "送出離開前輸入框出現草稿")

    try:
        hr._type(pane, kind.exit_command)
    except hr.RestartError as exc:
        reason = str(exc)
        hr.report_failure("agents-restart", f"窗格 {pane} ({kind.name}) 無法送出離開：{reason}")
        record_failure(pane, kind.name, reason)
        return RestartOutcome(pane, kind.name, "failed", reason)

    if not _wait_for_exit(pane, old_pid=pid):
        reason = f"打了 {kind.exit_command} 後 {int(EXIT_TIMEOUT)} 秒內沒有回到 shell"
        hr.report_failure("agents-restart", f"窗格 {pane} ({kind.name}) 重開失敗：{reason}")
        record_failure(pane, kind.name, reason)
        return RestartOutcome(pane, kind.name, "failed", reason)

    last_error = ""
    for _attempt in range(2):
        last_error = _attempt_resume_and_verify(pane, kind, old_session, old_bridge, resume_cmd)
        if not last_error:
            _restore_agent_name(pane, old_agent_name)
            clear_failure(pane)
            return RestartOutcome(
                pane, kind.name, "restarted", f"已重開並驗證 session {old_session}",
            )

    _ensure_not_bare_shell(pane, resume_cmd)
    summary = f"窗格 {pane} ({kind.name}) 重開失敗（重試後仍失敗）：{last_error}"
    hr.report_failure("agents-restart", summary)
    record_failure(pane, kind.name, last_error)
    return RestartOutcome(pane, kind.name, "failed", last_error)


def restart_panes(
    panes: list[str], *, dry_run: bool = False,
) -> list[RestartOutcome]:
    """Restart multiple panes, running other panes first and scheduling self-pane last."""
    self_pane = _current_self_pane()
    others = [p for p in panes if p != self_pane]
    self_targets = [p for p in panes if p == self_pane]
    outcomes = [restart_pane(pane, dry_run=dry_run) for pane in others]
    outcomes.extend(restart_pane(pane, dry_run=dry_run) for pane in self_targets)
    return outcomes


def run_detached(args: list[str]) -> int:
    """Detached entry point for restarting the caller's own herdr pane."""
    if len(args) != 1 or not args[0]:
        return 1
    pane = args[0]
    try:
        outcome = restart_pane(pane, wait_for_idle=True, allow_self=True)
        if outcome.status == "skipped":
            hr.report_failure(COMMAND, f"背景重開窗格 {pane} 已略過：{outcome.detail}")
            return 1
        return 0 if outcome.status == "restarted" else 1
    except hr.RestartError as exc:
        hr.report_failure(COMMAND, str(exc))
        return 1
    finally:
        with contextlib.suppress(OSError):
            _lock_path(pane).unlink(missing_ok=True)
