"""Inspect and safely restart stale Claude, Codex, and agy sessions in herdr panes.

Listing (`list_pane_agents`) is strictly read-only and never types into panes.
Restarting (`restart_pane` / `restart_panes`) only touches panes that are idle
for `QUIET_POLLS` consecutive readings with an empty input box; working,
blocked, or draft-holding panes are skipped and reported. Every keystroke goes
through `pane_driver`, under the pane's lock, from the identity check to the
verified resume. The pane hosting this acg process is never exited in the
foreground — it is handed to a detached `__agents-restart` child so `/exit`
cannot kill the caller. Without /proc, Claude can restart when herdr confirms
the foreground process and a separate shell, and its session record is readable.
"""

import contextlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import agy_accounts, pane_agents, pane_driver, paths, rc_autostart
from . import handoff_restart as hr
from .pane_driver import PaneError

COMMAND = "__agents-restart"
NOTIFY_COMMAND = "__agents-reload-notify"
QUIET_POLLS = pane_agents.QUIET_POLLS
IDLE_CHECK_DELAY = 1.0
POLL_SECONDS = 2.0
EXIT_TIMEOUT = pane_driver.EXIT_TIMEOUT
RESUME_TIMEOUT = 90.0
RELOAD_TIMEOUT = 30.0
NOTIFY_WAIT_LIMIT = 1800.0
RC_TIMEOUT = 15.0
TURN_LIMIT = hr.TURN_LIMIT
_CLAUDE_RELOAD_COMMAND = "/reload-plugins"
_RELOAD_STEP_LABEL = "重新載入 agent plugin"
_PROBE = pane_driver.STATUS_LIMIT + 5 * pane_driver.STATUS_KEY_DELAY + pane_driver.LOCK_WAIT
# 一格最壞要多久:探測、離開、兩次(接回+驗證)、兩次之間再離開一次
WORST_CASE_PER_PANE = int(
    QUIET_POLLS * IDLE_CHECK_DELAY + _PROBE
    + 2 * (EXIT_TIMEOUT + pane_driver.EXIT_HINT_WAIT)
    + 2 * (RESUME_TIMEOUT + _PROBE + RC_TIMEOUT)
) + 30
_RELOAD_WORST_CASE = int(
    QUIET_POLLS * IDLE_CHECK_DELAY + pane_driver.LOCK_WAIT + RELOAD_TIMEOUT
) + 15
# 每晚的排程在 nightly._RESTART_TIMEOUT 秒後砍掉這一輪:剩下的時間不夠一格最壞情況就不開始
RESTART_BUDGET = 1740.0
# Claude 還有背景工作時,/exit 會被取消:隔這麼久再試一次,總共最多等這麼久
BACKGROUND_RETRY_SECONDS = 60.0
BACKGROUND_WAIT_LIMIT = 1800.0
_RC_ACTIVE_MARKER = "remote-control is active"
_STOPPED = pane_driver.STOPPED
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
    # "restarted" | "reloaded" | "notified" | "scheduled" | "dry_run" | "skipped" | "timed_out" | "failed"
    status: str
    detail: str
    # 有背景工作在跑,/exit 被取消:窗格原封不動,背景工作做完後可以再試
    background: bool = False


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


def forget_closed_panes() -> dict[str, dict[str, str]]:
    """The failures still worth telling: a pane closed since can never succeed, so its line never went away.

    Only after a day: a herdr that just came back may not list every pane yet.
    """
    records = failures()
    if not records:
        return {}
    try:
        panes = pane_driver.result("pane", "list").get("panes")
    except (OSError, RuntimeError, ValueError, pane_driver.PaneError):
        return records
    if not isinstance(panes, list):
        return records
    here = {pane.get("pane_id") for pane in panes if isinstance(pane, dict)}
    yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    kept = {pane: entry for pane, entry in records.items() if pane in here or entry["when"] > yesterday}
    if kept != records:
        _save_failures(kept)
    return kept


def clear_failure(pane: str) -> None:
    records = failures()
    if pane in records:
        del records[pane]
        _save_failures(records)


# ─── herdr queries (read-only) ────────────────────────────────


def _pane_labels() -> dict[str, str]:
    listed = pane_driver.call("pane", "list", timeout=10.0)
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
    listed = pane_driver.call("agent", "list", timeout=10.0)
    if listed is None or "error" in listed:
        return None
    agents = listed.get("result", {}).get("agents")
    return [a for a in agents if isinstance(a, dict)] if isinstance(agents, list) else []


def _codex_hint_trusted(sid: str, agent: dict, pid: "int | None", raw_agents: list[dict]) -> bool:
    """Whether herdr's Codex session value is good enough to show in a listing.

    The shared app-server can attach another pane's thread to this one. A
    rollout cwd that matches the pane's cwd rules out other directories but
    not another Codex pane in the same directory, so that case shows `?`.
    """
    if not pane_agents.verify_codex_session_cwd(sid, agent, pid)[0]:
        return False
    here = pane_agents.pane_cwd(agent)
    return not any(
        other is not agent and other.get("agent") == pane_agents.CODEX.name
        and pane_agents._normalize_cwd(pane_agents.pane_cwd(other)) == pane_agents._normalize_cwd(here)
        for other in raw_agents
    )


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
        if kind == pane_agents.CODEX and sid and not _codex_hint_trusted(sid, agent, pid, raw_agents):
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


def _current_self_pane() -> str:
    return pane_driver.self_pane()


def _valid_agent_name(agent: dict) -> str:
    """Return herdr's agent name when valid for `herdr agent rename`, else ''."""
    raw = str(agent.get("name") or "").strip()
    return raw if _HERDR_AGENT_NAME.fullmatch(raw) else ""


def _restore_agent_name(pane: str, name: str) -> None:
    """Restore herdr's agent name after restart (herdr clears it when the agent exits)."""
    if not name or not _HERDR_AGENT_NAME.fullmatch(name):
        return
    with contextlib.suppress(PaneError):
        current = pane_driver.agent(pane) or {}
        if current.get("name") == name:
            return
    answer = pane_driver.call("agent", "rename", pane, name, timeout=10.0)
    if not isinstance(answer, dict) or answer.get("error"):
        hr.report_failure(
            "agents-restart",
            f"窗格 {pane} 已重開，但還原 herdr agent 名稱 {name!r} 失敗",
            notify=False,
        )


def schedule_self_restart(pane: str) -> str:
    """Schedule a detached restart for the pane hosting this acg process."""
    pane_driver.claim_schedule(pane)
    return pane_driver.spawn_detached([COMMAND, pane], pane)


# ─── restart execution ────────────────────────────────────────


def _check_quiet_idle(pane: str, *, wait_for_idle: bool) -> "tuple[dict | None, str]":
    """Verify `QUIET_POLLS` consecutive stopped (idle/done) readings; returns (agent, reason)."""
    if wait_for_idle:
        deadline = time.monotonic() + TURN_LIMIT
        quiet = 0
        while True:
            try:
                agent = pane_driver.agent(pane)
            except pane_driver.HerdrUnavailable:
                agent, quiet = {}, 0
            if agent is None:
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

    agent: dict | None = {}
    for attempt in range(QUIET_POLLS):
        try:
            agent = pane_driver.agent(pane)
        except pane_driver.HerdrUnavailable as exc:
            return None, str(exc)
        if agent is None:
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


def _verify_claude_rc(pane: str, old_bridge: str, timeout: float = RC_TIMEOUT) -> str:
    """Verify new Claude RC keeps `old_bridge` (or gets a new one when forced) and shows active."""
    from . import messaging

    deadline = time.monotonic() + timeout
    while True:
        pid = pane_agents.pane_pid(pane, pane_agents.CLAUDE)
        record = pane_agents.claude_session_record(pid)
        new_bridge = str(record.get("bridgeSessionId") or "").strip()
        shown = pane_driver.text("pane", "read", "--source", "visible", "--format", "ansi", pane)
        has_banner = _RC_ACTIVE_MARKER in messaging._strip_ansi(shown).lower()
        bridge_ok = (new_bridge == old_bridge) if old_bridge else bool(new_bridge)
        if bridge_ok and has_banner:
            return ""
        if time.monotonic() >= deadline:
            reasons: list[str] = []
            if not bridge_ok:
                if old_bridge:
                    reasons.append(
                        f"bridgeSessionId 不符（預期 {old_bridge}，實際 {new_bridge or '無'}）"
                    )
                else:
                    reasons.append("未取得 bridgeSessionId")
            if not has_banner:
                reasons.append(f"畫面未出現 {_RC_ACTIVE_MARKER!r}")
            return "；".join(reasons)
        time.sleep(POLL_SECONDS)


def _identity(pane: str, agent: dict, kind: pane_agents.Kind, pid: int) -> str:
    """The conversation to resume: typed `/status` for Codex, the session record otherwise."""
    if kind == pane_agents.CODEX:
        return pane_driver.codex_status_session(pane, pid)
    if kind == pane_agents.CLAUDE and not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
        record = pane_agents.claude_session_record(pid)
        session = record.get("sessionId")
        if (
            record.get("kind", "interactive") == "interactive"
            and record.get("entrypoint", "cli") == "cli"
            and isinstance(session, str) and pane_agents._UUID_EXACT.fullmatch(session)
        ):
            return session
        raise PaneError("讀不到可驗證的 Claude session 記錄，無法安全重開")
    return pane_driver.current_session(pane, agent, kind, pid)


def check_agy_account(home: str) -> None:
    """Refuse, before anything is typed, to start agy where it could run as another account."""
    try:
        agy_accounts.ensure(home)
    except (agy_accounts.AccountError, OSError) as exc:
        raise PaneError(f"{exc};沒有動這格") from exc


def account_env(kind: pane_agents.Kind, pid: int) -> dict:
    """The account to bring this pane back on; raises when it cannot be told or must not start."""
    env = pane_agents.account_env(kind, pid)
    if kind == pane_agents.AGY and agy_accounts.accounts():
        check_agy_account(env.get("HOME", ""))
    return env


def _resume_command(
    kind: pane_agents.Kind, session: str, cenv: dict, bridge: str, *, force_rc: bool = False,
) -> str:
    """The command that resumes `session`; `cenv` is the account's environment read before exit."""
    if kind == pane_agents.CODEX:
        # 沒設 CODEX_HOME 的 Codex 用的是預設目錄:寫明,接回時才不會被 shell 函式換成別的帳號
        return kind.resume_command(
            session,
            home=cenv.get("CODEX_HOME") or str(paths.CODEX_HOME),
            sqlite_home=cenv.get("CODEX_SQLITE_HOME", ""),
        )
    if kind == pane_agents.CLAUDE:
        return kind.resume_command(session, rc=bool(bridge) or force_rc)
    return kind.resume_command(session, home=cenv.get("HOME", ""))


def _resume_and_verify(
    pane: str, kind: pane_agents.Kind, session: str, bridge: str, resume_cmd: str,
    old_pid: int, terminal: str, *, force_rc: bool = False,
) -> str:
    """Type the resume command at the shell and verify; '' on success or the reason."""
    try:
        pane_driver.type_into_shell(pane, resume_cmd, old_pid, terminal=terminal)
    except PaneError as exc:
        return str(exc)
    resumed, err = pane_driver.wait_settled(pane, kind, RESUME_TIMEOUT)
    if resumed is None:
        return f"重開後{err}"
    new_pid = pane_agents.pane_pid(pane, kind)
    if new_pid is None:
        return "重開後找不到窗格裡的新行程"
    try:
        now = _identity(pane, resumed, kind, new_pid)
    except PaneError as exc:
        return str(exc)
    if not pane_driver._same(now, session, kind.name):
        return f"重開後 session id 不符（預期 {session}，實際 {now or '無'}）"
    if kind == pane_agents.CLAUDE and (bridge or force_rc):
        rc_err = _verify_claude_rc(pane, bridge)
        if rc_err:
            return rc_err
    settled, err = pane_driver.wait_settled(pane, kind, RESUME_TIMEOUT)
    if settled is None:
        return f"重開驗證後{err}"
    return ""


def _before_retry(pane: str, kind: pane_agents.Kind, session: str) -> str:
    """Get back to a bare shell before the second attempt; '' when ready, else why not.

    The first attempt may have left an agent that is blocked, busy, still
    booting or holding the wrong conversation: only an idle one with an empty
    box is exited, and a booting one is left alone.
    """
    try:
        record = pane_driver.agent(pane)
    except PaneError as exc:
        return str(exc)
    if record is None:
        return "" if pane_driver.shell_ready(pane) else "窗格的 shell 沒有回到前景(可能還在啟動)"
    pid = pane_agents.pane_pid(pane, kind)
    if pid is None:
        return "找不到重開後的行程"
    try:
        expected = "" if pane_agents._is_proc_available(pane_agents.PROC_ROOT) else session
        pane_driver.exit_agent(pane, kind, expected, pid)
    except PaneError as exc:
        return str(exc)
    return ""


def _ensure_not_bare_shell(pane: str, resume_cmd: str, old_pid: int, terminal: str = "") -> None:
    """Never leave a bare shell behind after a failed restart; never type into anything else."""
    with contextlib.suppress(PaneError):
        pane_driver.type_into_shell(pane, resume_cmd, old_pid, terminal=terminal)


def _fail(pane: str, kind: str, reason: str) -> RestartOutcome:
    hr.report_failure("agents-restart", f"窗格 {pane} ({kind}) 重開失敗：{reason}")
    record_failure(pane, kind, reason)
    return RestartOutcome(pane, kind, "failed", reason)


def _native_restart_target(pane: str, agent: dict, kind: pane_agents.Kind) -> int:
    if kind == pane_agents.CODEX:
        raise PaneError("讀不到原行程的 CODEX_HOME／CODEX_SQLITE_HOME，無法保留 Codex 帳號與資料庫")
    pid = pane_agents.pane_pid(pane, kind)
    if pid is None:
        suffix = "（presence lock 需要它的行程）" if kind == pane_agents.AGY else ""
        raise PaneError(f"herdr 無法確認窗格裡的 {kind.name} 前景行程{suffix}，無法安全重開")
    # Antigravity 沒有 session 記錄檔,只有它握著的 presence lock;問不出是哪一段就不重開,
    # 用 herdr 回報的 id 可能是 /clear 之前的舊對話
    if kind == pane_agents.AGY and agy_accounts.accounts():
        raise PaneError("這台有兩個以上的 Antigravity 帳號,但讀不到原行程的環境變數,分不出這格是哪一個；不重開")
    if kind == pane_agents.AGY and not pane_agents.agy_presence_session(pid):
        raise PaneError("讀不到 Antigravity 的即時對話記錄（presence lock），無法安全重開")
    info = pane_driver.process_info(pane)
    shell = info.get("shell_pid")
    if type(shell) is not int or shell <= 0 or shell == pid or not info.get("foreground_process_group_id"):
        raise PaneError("herdr 無法確認 Claude 離開後可以回到窗格的 shell，無法安全重開")
    _identity(pane, agent, kind, pid)
    return pid


def restart_pane(
    pane: str,
    *,
    dry_run: bool = False,
    wait_for_idle: bool = False,
    allow_self: bool = False,
    agy_home: str = "",
) -> RestartOutcome:
    """Safely restart one herdr pane agent in place while preserving its session.

    `agy_home` brings an Antigravity conversation back under another account.
    """
    has_proc = pane_agents._is_proc_available(pane_agents.PROC_ROOT)
    if not allow_self and not dry_run and pane == _current_self_pane():
        if not has_proc:
            kind_name = ""
            try:
                current = pane_driver.agent(pane) or {}
                kind_name = str(current.get("agent") or "")
                kind = pane_agents.get_kind(kind_name)
                if kind is None:
                    raise PaneError("窗格裡沒有支援重開的 agent")
                _native_restart_target(pane, current, kind)
            except PaneError as exc:
                return RestartOutcome(pane, kind_name, "skipped", str(exc))
        try:
            schedule_self_restart(pane)
        except PaneError as exc:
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
    try:
        pid = pane_agents.pane_pid(pane, kind) if has_proc else _native_restart_target(pane, agent, kind)
    except PaneError as exc:
        return RestartOutcome(pane, kind.name, "skipped", str(exc))
    if pid is None:
        return RestartOutcome(pane, kind.name, "skipped", f"找不到窗格裡的 {kind.name} 行程;不重開")

    try:
        blocked = pane_driver.box_problem(*pane_driver.read_box(pane, kind.name, redraw=not dry_run))
    except PaneError as exc:
        return RestartOutcome(pane, kind.name, "skipped", str(exc))
    if blocked:
        return RestartOutcome(pane, kind.name, "skipped", blocked)

    if dry_run:
        if kind == pane_agents.CODEX:
            return RestartOutcome(
                pane, kind.name, "dry_run",
                "將重開（執行時先以 /status 取得 session id,離開時再比對 Codex 印出的 id）",
            )
        session = _identity(pane, agent, kind, pid)
        if not session:
            return RestartOutcome(pane, kind.name, "skipped", "讀不到 session id，無法安全重開")
        bridge = _bridge(kind, pid)
        force_rc = kind == pane_agents.CLAUDE and rc_autostart.enabled()
        return RestartOutcome(
            pane, kind.name, "dry_run",
            f"將重開：{_resume_command(kind, session, pane_agents.account_env(kind, pid), bridge, force_rc=force_rc)}",
        )

    # 從確認身分到接回驗證都握著這一格的鎖:acg msg、交接清空、換帳號都插不進來
    try:
        with pane_driver.pane_lock(pane):
            return _restart_locked(pane, kind, agy_home)
    except PaneError as exc:
        return RestartOutcome(pane, kind.name, "skipped", str(exc))


def _bridge(kind: pane_agents.Kind, pid: int) -> str:
    if kind != pane_agents.CLAUDE:
        return ""
    return str(pane_agents.claude_session_record(pid).get("bridgeSessionId") or "").strip()


def _restart_locked(pane: str, kind: pane_agents.Kind, agy_home: str = "") -> RestartOutcome:
    # 鎖之前讀到的都可能已經變了(開了 /rc、改了名字、換了行程):在鎖裡重讀
    agent = pane_driver.agent(pane)
    if agent is None or agent.get("agent") != kind.name:
        return RestartOutcome(pane, kind.name, "skipped", "窗格裡的 agent 在上鎖前換了")
    pid = (
        pane_agents.pane_pid(pane, kind) if pane_agents._is_proc_available(pane_agents.PROC_ROOT)
        else _native_restart_target(pane, agent, kind)
    )
    if pid is None:
        return RestartOutcome(pane, kind.name, "skipped", f"找不到窗格裡的 {kind.name} 行程;不重開")
    terminal = str(pane_driver.pane_info(pane).get("terminal_id") or "")
    if not terminal:
        return RestartOutcome(pane, kind.name, "skipped", "讀不到窗格的終端 id;不重開")
    bridge = _bridge(kind, pid)
    force_rc = kind == pane_agents.CLAUDE and rc_autostart.enabled()
    agent_name = _valid_agent_name(agent)

    try:
        session = _identity(pane, agent, kind, pid)
    except PaneError as exc:
        return RestartOutcome(pane, kind.name, "skipped", str(exc))
    if not session:
        return RestartOutcome(pane, kind.name, "skipped", "讀不到 session id，無法安全重開")

    # 行程離開後 /proc/<pid>/environ 就讀不到了:帳號環境要在 /exit 之前記下
    original = account_env(kind, pid)
    if agy_home:
        check_agy_account(agy_home)
    cenv = {"HOME": agy_home} if agy_home else original
    try:
        printed = pane_driver.exit_agent(pane, kind, session, pid)
    except pane_driver.BackgroundWorkRunning as exc:
        return RestartOutcome(pane, kind.name, "skipped", str(exc), background=True)
    except pane_driver.ExitNotConfirmed as exc:
        return _fail(pane, kind.name, str(exc))
    except PaneError as exc:
        # /exit 還沒打出去就被擋下(草稿、忙碌、換了對話):這格沒被動到,只是略過
        return RestartOutcome(pane, kind.name, "skipped", str(exc))

    note = ""
    if printed and not pane_driver._same(printed, session, kind.name):
        # /status 之後對話又變了:接回離開的那個行程真正在跑的對話
        note = f"；退出前 /status 是 {session}，離開時 Codex 印出 {printed}，已接回後者"
        session = printed
    resume_cmd = _resume_command(kind, session, cenv, bridge, force_rc=force_rc)

    last_error = ""
    for attempt in range(2):
        if attempt:
            blocker = _before_retry(pane, kind, session)
            if blocker:
                last_error = f"{last_error}；沒有重試：{blocker}"
                break
        last_error = _resume_and_verify(
            pane, kind, session, bridge, resume_cmd, pid, terminal, force_rc=force_rc,
        )
        if not last_error:
            _restore_agent_name(pane, agent_name)
            if note:
                return _fail(pane, kind.name, note.lstrip("；"))
            clear_failure(pane)
            return RestartOutcome(pane, kind.name, "restarted", f"已重開並驗證 session {session}")

    if agy_home:
        # 換帳號沒成功:回到原本的帳號,對話還是同一段
        resume_cmd = _resume_command(kind, session, original, bridge)
        if not _before_retry(pane, kind, session) and not _resume_and_verify(
            pane, kind, session, bridge, resume_cmd, pid, terminal,
        ):
            _restore_agent_name(pane, agent_name)
            return RestartOutcome(pane, kind.name, "failed", f"沒有換成帳號：{last_error}；已用原本的帳號接回對話")
    _ensure_not_bare_shell(pane, resume_cmd, pid, terminal)
    return _fail(pane, kind.name, f"重試後仍失敗：{last_error}{note}")


def restart_panes(
    panes: list[str], *, dry_run: bool = False, budget: float = RESTART_BUDGET,
    on_wait: "Callable[[str], None] | None" = None,
) -> list[RestartOutcome]:
    """Restart panes one by one, the caller's own pane last (scheduled in the background).

    A pane is only started when the rest of `budget` covers its worst case,
    so the nightly timeout never kills a restart between `/exit` and resume.
    """
    self_pane = _current_self_pane()
    others = [p for p in panes if p != self_pane]
    self_targets = [p for p in panes if p == self_pane]
    deadline = time.monotonic() + budget
    outcomes: list[RestartOutcome] = []
    for pane in others:
        if not dry_run and deadline - time.monotonic() < WORST_CASE_PER_PANE:
            outcomes.append(RestartOutcome(
                pane, "", "skipped",
                f"這一輪剩下的時間不夠重開一格（最壞要 {WORST_CASE_PER_PANE} 秒），留給下次",
            ))
            continue
        outcomes.append(restart_pane(pane, dry_run=dry_run))
    if not dry_run:
        outcomes = wait_out_background(
            outcomes, restart_pane, deadline=deadline - WORST_CASE_PER_PANE,
            on_wait=on_wait,
        )
    outcomes.extend(restart_pane(pane, dry_run=dry_run) for pane in self_targets)
    return outcomes


def wait_out_background(
    outcomes: list[RestartOutcome],
    retry: "Callable[[str], RestartOutcome]",
    *,
    deadline: float,
    on_wait: "Callable[[str], None] | None" = None,
) -> list[RestartOutcome]:
    """Retry the panes that could not exit for background work, until it is done.

    Each retry waits `BACKGROUND_RETRY_SECONDS`; a pane whose status line
    still counts background work is not asked, so the question does not pop
    up for nothing. Panes still busy at the deadline, or after
    `BACKGROUND_WAIT_LIMIT`, are skipped and say so: they are left exactly as
    they were and the next round tries again. Background work is never stopped.
    """
    started = time.monotonic()
    deadline = min(deadline, started + BACKGROUND_WAIT_LIMIT)
    result = list(outcomes)
    pending = [i for i, outcome in enumerate(result) if outcome.background]
    if pending and on_wait is not None and started + BACKGROUND_RETRY_SECONDS <= deadline:
        names = "、".join(result[i].pane for i in pending)
        on_wait(
            f"{names} 還有背景工作在跑:等它做完再重開(每 {int(BACKGROUND_RETRY_SECONDS)} 秒看一次,"
            f"最多等 {_about(deadline - started)}),不會停掉背景工作"
        )
    while pending and time.monotonic() + BACKGROUND_RETRY_SECONDS <= deadline:
        time.sleep(BACKGROUND_RETRY_SECONDS)
        still: list[int] = []
        for i in pending:
            pane = result[i].pane
            if pane_driver.background_work_shown(pane) or time.monotonic() > deadline:
                still.append(i)
                continue
            result[i] = retry(pane)
            if result[i].background:
                still.append(i)
        pending = still
    waited = _about(max(time.monotonic() - started, 0.0))
    for i in pending:
        item = result[i]
        result[i] = RestartOutcome(
            item.pane, item.kind, "skipped",
            f"背景工作還在跑(等了 {waited}),沒有離開、窗格維持原狀,"
            "背景工作沒有被停掉;這次沒有重開,下次再試",
            background=True,
        )
    return result


# ─── plugin reload in idle panes ──────────────────────────────


def _about(seconds: float) -> str:
    """A rough length of time for people: '約 25 分鐘', or seconds under a minute."""
    return f"約 {round(seconds / 60)} 分鐘" if seconds >= 60 else f"{int(seconds)} 秒"


def _format_wait_limit(wait_limit: float) -> str:
    minutes = int(wait_limit // 60)
    if minutes >= 1 and int(wait_limit) % 60 == 0:
        return f"{minutes} 分鐘"
    return f"{int(wait_limit)} 秒"


def _plugin_version_for(kind: pane_agents.Kind) -> str:
    from . import claude_plugin

    versions = claude_plugin.installed_plugin_versions()
    raw = versions.get(kind.name)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, dict):
        found = [v.strip() for v in raw.values() if isinstance(v, str) and v.strip()]
        if found:
            return max(found, key=claude_plugin._version_key)
    return claude_plugin._target_version(claude_plugin._release_ref()) or ""


def _plugin_reload_notice(pane: str, kind: pane_agents.Kind, version: str = "") -> str:
    prefix = f"acg plugin 已更新到 {version}" if version else "acg plugin 已更新"
    return (
        f"{prefix}，請告知使用者需要重開這個窗格，"
        f"或執行 {paths.ENTRYPOINT} agents restart {pane} 以載入新版 plugin"
    )


def _deferrable_reason(pane: str, agent: dict, kind: pane_agents.Kind) -> str:
    """Return why a busy/draft pane should wait for a deferred herdr notice, else ''."""
    status = str(agent.get("agent_status") or "")
    if status == "working":
        return "正在忙（working）"
    if status not in _STOPPED:
        return ""
    from . import messaging

    try:
        shown = pane_driver.screen(pane)
    except PaneError:
        return ""
    if shown.strip() and messaging._input_state(shown, kind.name) == "draft":
        return "輸入框有草稿"
    return ""


def schedule_reload_notify(
    pane: str,
    kind: pane_agents.Kind,
    version: str = "",
    *,
    wait_limit: "float | None" = None,
) -> str:
    """Schedule a detached waiter to notify `pane` via herdr once idle with an empty box."""
    limit = NOTIFY_WAIT_LIMIT if wait_limit is None else wait_limit
    pane_driver.claim_schedule(pane)
    return pane_driver.spawn_detached(
        [NOTIFY_COMMAND, pane, kind.name, version or "-", str(max(1, int(limit)))],
        pane,
    )


def _record_reload_notify_timeout(pane: str, kind_name: str, detail: str) -> None:
    """Persist a deferred plugin-notify timeout into `autoupdate-last.json`."""
    from . import autoupdate
    from .locking import exclusive_lock

    entry = f"{pane} ({kind_name}): {detail}"
    with exclusive_lock(".acg-autoupdate-result.lock"):
        last = autoupdate.last_run()
        existing = next(
            (step for step in (last["steps"] if last else []) if step.name == _RELOAD_STEP_LABEL),
            None,
        )
        if existing is not None and existing.warn and existing.note and pane not in existing.note:
            note = f"{existing.note}；{entry}"
        else:
            note = entry
        autoupdate.record_step(autoupdate.Step(_RELOAD_STEP_LABEL, ok=True, warn=True, note=note))


def _wait_and_notify_panes(
    deferred: "list[tuple[str, pane_agents.Kind, str]]",
    *,
    wait_limit: "float | None" = None,
) -> list[RestartOutcome]:
    """Wait concurrently up to `wait_limit` for busy/draft panes to go idle & empty, then notify."""
    from . import messaging

    limit = NOTIFY_WAIT_LIMIT if wait_limit is None else wait_limit
    deadline = time.monotonic() + limit
    pending: dict[str, tuple[pane_agents.Kind, str]] = {
        pane: (kind, version) for pane, kind, version in deferred
    }
    quiet: dict[str, int] = dict.fromkeys(pending, 0)
    results: dict[str, RestartOutcome] = {}
    last_skip: dict[str, str] = {}

    while pending:
        for pane in list(pending):
            kind, version = pending[pane]
            try:
                agent = pane_driver.agent(pane)
            except pane_driver.HerdrUnavailable:
                quiet[pane] = 0
                continue
            if agent is None or agent.get("agent") != kind.name:
                results[pane] = RestartOutcome(
                    pane, kind.name, "skipped", "等候期間窗格已離開或切換 agent，略過通知",
                )
                del pending[pane]
                continue
            status = str(agent.get("agent_status") or "")
            if status not in _STOPPED:
                quiet[pane] = 0
                continue
            quiet[pane] += 1
            if quiet[pane] < QUIET_POLLS:
                continue
            try:
                shown = pane_driver.screen(pane)
            except PaneError:
                quiet[pane] = 0
                continue
            if not shown.strip() or messaging._input_state(shown, kind.name) != "empty":
                continue
            if kind == pane_agents.CLAUDE:
                # Claude 自己會執行斜線指令:閒下來就直接重新載入,不用請它轉告使用者
                outcome = _reload_claude_pane(pane)
                if outcome.status == "skipped" and not _gone(outcome.detail):
                    last_skip[pane] = outcome.detail
                    quiet[pane] = 0
                    continue
                results[pane] = outcome
                del pending[pane]
                continue
            notice = _plugin_reload_notice(pane, kind, version)
            try:
                messaging.send_herdr_notice(pane, kind.name, notice, allow_working=False)
            except messaging.MessagingError as exc:
                cause = exc.__cause__
                if isinstance(
                    cause, (pane_driver.PaneNotReady, pane_driver.PaneBusy, pane_driver.HerdrUnavailable),
                ):
                    quiet[pane] = 0
                    continue
                results[pane] = RestartOutcome(pane, kind.name, "failed", str(exc))
                del pending[pane]
                continue
            results[pane] = RestartOutcome(pane, kind.name, "notified", f"已於閒置後送出通知：{notice}")
            del pending[pane]

        if not pending:
            break
        if time.monotonic() >= deadline:
            limit_text = _format_wait_limit(limit)
            for pane, (kind, _version) in pending.items():
                why = (
                    f"最後一次沒送出的原因：{last_skip[pane]}" if pane in last_skip
                    else "仍未閒置或輸入框仍有草稿"
                )
                results[pane] = RestartOutcome(
                    pane, kind.name, "timed_out", f"等候超過 {limit_text}{why}，未送出{_action(kind)}",
                )
            break
        time.sleep(POLL_SECONDS)

    return [results[pane] for pane, _kind, _version in deferred if pane in results]


def _reload_claude_pane(pane: str, *, dry_run: bool = False) -> RestartOutcome:
    kind = pane_agents.CLAUDE
    agent, skip_reason = _check_quiet_idle(pane, wait_for_idle=False)
    if agent is None:
        return RestartOutcome(pane, kind.name, "skipped", skip_reason)
    if agent.get("agent") != kind.name:
        return RestartOutcome(
            pane, str(agent.get("agent") or ""), "skipped",
            f"窗格裡已不是 {kind.name}",
        )

    from . import messaging

    try:
        shown = pane_driver.screen(pane)
    except PaneError as exc:
        return RestartOutcome(pane, kind.name, "skipped", str(exc))
    if not shown.strip():
        return RestartOutcome(pane, kind.name, "skipped", "讀不到窗格畫面，無法確認輸入框空白")
    box = messaging._input_state(shown, kind.name)
    if box == "draft":
        return RestartOutcome(pane, kind.name, "skipped", "輸入框有草稿")
    if box != "empty":
        return RestartOutcome(pane, kind.name, "skipped", "找不到輸入框（可能在選單或確認畫面）")

    if dry_run:
        return RestartOutcome(pane, kind.name, "dry_run", f"將送出 {_CLAUDE_RELOAD_COMMAND}")

    try:
        with pane_driver.pane_lock(pane):
            locked_agent = pane_driver.agent(pane)
            if locked_agent is None or locked_agent.get("agent") != kind.name:
                return RestartOutcome(pane, kind.name, "skipped", "窗格裡的 agent 在上鎖前換了")
            pid = pane_agents.pane_pid(pane, kind)
            if pane_agents._is_proc_available(pane_agents.PROC_ROOT) and pid is None:
                return RestartOutcome(pane, kind.name, "skipped", f"找不到窗格裡的 {kind.name} 行程;不送出")
            session = pane_driver.current_session(pane, locked_agent, kind, pid)
            if not session:
                # 空字串會被當成「不用比對對話」
                return RestartOutcome(pane, kind.name, "skipped", "讀不到窗格現在是哪一段對話；不送出")
            pane_driver.type_into_agent(pane, kind, session, _CLAUDE_RELOAD_COMMAND, pid=pid)
            settled, err = pane_driver.wait_settled(pane, kind, RELOAD_TIMEOUT)
    except pane_driver.HerdrUnavailable as exc:
        if "可能已經送到" in str(exc):
            return RestartOutcome(pane, kind.name, "failed", str(exc))
        return RestartOutcome(pane, kind.name, "skipped", str(exc))
    except PaneError as exc:
        if str(exc).startswith("herdr:"):
            return RestartOutcome(pane, kind.name, "failed", str(exc))
        return RestartOutcome(pane, kind.name, "skipped", str(exc))

    if settled is None:
        return RestartOutcome(pane, kind.name, "failed", f"送出 {_CLAUDE_RELOAD_COMMAND} 後{err}")
    return RestartOutcome(pane, kind.name, "reloaded", f"已送出 {_CLAUDE_RELOAD_COMMAND}")


def _gone(detail: str) -> bool:
    """A skip that waiting cannot fix: the Claude in the pane left or was replaced."""
    return any(mark in detail for mark in ("沒有 agent", "已不是", "上鎖前換了", "行程"))


def _action(kind: pane_agents.Kind) -> str:
    return _CLAUDE_RELOAD_COMMAND if kind == pane_agents.CLAUDE else "通知"


def _is_deferrable_skip(outcome: RestartOutcome) -> bool:
    return outcome.status == "skipped" and ("正在忙" in outcome.detail or "草稿" in outcome.detail)


def _schedule_or_dry_run_notify(
    pane: str,
    kind: pane_agents.Kind,
    reason: str,
    *,
    dry_run: bool,
    version: str,
    wait_limit: float,
) -> RestartOutcome:
    limit_text = _format_wait_limit(wait_limit)
    if dry_run:
        return RestartOutcome(
            pane, kind.name, "dry_run",
            f"{reason}；正式執行將排程等待閒置且輸入框空白後送出{_action(kind)}（上限 {limit_text}）",
        )
    ver = version or _plugin_version_for(kind)
    try:
        schedule_reload_notify(pane, kind, ver, wait_limit=wait_limit)
    except PaneError as exc:
        return RestartOutcome(pane, kind.name, "skipped", str(exc))
    return RestartOutcome(
        pane, kind.name, "scheduled",
        f"{reason}，已排程等待閒置且輸入框空白後送出{_action(kind)}（上限 {limit_text}）",
    )


def reload_plugin_pane(
    pane: str,
    *,
    dry_run: bool = False,
    kind_hint: str = "",
    version: str = "",
    wait_limit: "float | None" = None,
    defer_notify: bool = True,
) -> RestartOutcome:
    """Refresh an idle agent pane after an acg plugin update, or defer a herdr notice.

    Idle empty-box Claude Code panes receive `/reload-plugins` in place via
    `pane_driver`; idle Codex and Antigravity panes delegate to `restart_pane`.
    Working or draft-holding panes are scheduled for a deferred `acg msg`
    notification once idle with an empty input box (up to `NOTIFY_WAIT_LIMIT`).
    Blocked panes and the caller's own pane are always skipped.
    """
    if pane == _current_self_pane():
        return RestartOutcome(pane, kind_hint, "skipped", "目前所在窗格，略過")

    try:
        agent = pane_driver.agent(pane)
    except PaneError as exc:
        return RestartOutcome(pane, kind_hint, "skipped", str(exc))
    if agent is None:
        return RestartOutcome(pane, kind_hint, "skipped", "窗格裡沒有 agent")

    kind = pane_agents.get_kind(str(agent.get("agent") or ""))
    if kind is None:
        return RestartOutcome(
            pane, str(agent.get("agent") or ""), "skipped",
            "不是支援的 agent（僅支援 claude/codex/agy）",
        )

    limit = NOTIFY_WAIT_LIMIT if wait_limit is None else wait_limit
    reason = _deferrable_reason(pane, agent, kind)
    if reason and defer_notify:
        return _schedule_or_dry_run_notify(
            pane, kind, reason, dry_run=dry_run, version=version, wait_limit=limit,
        )

    if kind == pane_agents.CLAUDE:
        outcome = _reload_claude_pane(pane, dry_run=dry_run)
    else:
        outcome = restart_pane(pane, dry_run=dry_run)
        if not outcome.kind:
            outcome = RestartOutcome(outcome.pane, kind.name, outcome.status, outcome.detail)

    if defer_notify and _is_deferrable_skip(outcome):
        return _schedule_or_dry_run_notify(
            pane, kind, outcome.detail, dry_run=dry_run, version=version, wait_limit=limit,
        )
    return outcome


def reload_plugin_panes(
    *,
    dry_run: bool = False,
    kinds: "set[str] | None" = None,
    budget: float = RESTART_BUDGET,
    wait: bool = False,
    wait_limit: "float | None" = None,
) -> "list[RestartOutcome] | None":
    """Reload acg plugins in local herdr panes; busy/draft panes wait for a herdr notice."""
    items = list_pane_agents()
    if items is None:
        return None
    if kinds is not None:
        items = [item for item in items if item.kind.name in kinds]

    self_pane = _current_self_pane()
    deadline = time.monotonic() + budget
    limit = NOTIFY_WAIT_LIMIT if wait_limit is None else wait_limit
    outcomes: list[RestartOutcome] = []
    deferred: list[tuple[str, pane_agents.Kind, str]] = []
    version_cache: dict[str, str] = {}

    def _ver(kind: pane_agents.Kind) -> str:
        if kind.name not in version_cache:
            version_cache[kind.name] = _plugin_version_for(kind)
        return version_cache[kind.name]

    for item in items:
        if item.pane == self_pane:
            outcomes.append(RestartOutcome(item.pane, item.kind.name, "skipped", "目前所在窗格，略過"))
            continue
        if wait and not dry_run:
            try:
                agent = pane_driver.agent(item.pane)
            except PaneError as exc:
                outcomes.append(RestartOutcome(item.pane, item.kind.name, "skipped", str(exc)))
                continue
            if agent is None:
                outcomes.append(RestartOutcome(item.pane, item.kind.name, "skipped", "窗格裡沒有 agent"))
                continue
            if _deferrable_reason(item.pane, agent, item.kind):
                deferred.append((item.pane, item.kind, _ver(item.kind)))
                continue
        if not dry_run:
            needed = _RELOAD_WORST_CASE if item.kind == pane_agents.CLAUDE else WORST_CASE_PER_PANE
            if deadline - time.monotonic() < needed:
                outcomes.append(RestartOutcome(
                    item.pane, item.kind.name, "skipped",
                    f"這一輪剩下的時間不夠重新載入這一格（最壞要 {needed} 秒），留給下次",
                ))
                continue
        outcome = reload_plugin_pane(
            item.pane,
            dry_run=dry_run,
            kind_hint=item.kind.name,
            version=_ver(item.kind),
            wait_limit=limit,
            defer_notify=not wait,
        )
        if wait and not dry_run and _is_deferrable_skip(outcome):
            deferred.append((item.pane, item.kind, _ver(item.kind)))
            continue
        outcomes.append(outcome)

    if deferred:
        outcomes.extend(_wait_and_notify_panes(deferred, wait_limit=limit))
    return outcomes


def run_notify_detached(args: list[str]) -> int:
    """Detached worker: wait for one busy/draft pane to go idle & empty, then send herdr notice."""
    if len(args) != 4 or not args[0] or not args[1]:
        return 1
    pane, kind_name, version_arg, wait_text = args
    kind = pane_agents.get_kind(kind_name)
    if kind is None:
        return 1
    try:
        wait_limit = float(int(wait_text))
    except ValueError:
        return 1
    if wait_limit <= 0:
        return 1
    version = "" if version_arg == "-" else version_arg
    try:
        outcomes = _wait_and_notify_panes([(pane, kind, version)], wait_limit=wait_limit)
        if not outcomes:
            return 0
        outcome = outcomes[0]
        if outcome.status == "timed_out":
            hr.report_failure(NOTIFY_COMMAND, f"窗格 {pane} ({kind.name}) {outcome.detail}")
            _record_reload_notify_timeout(pane, kind.name, outcome.detail)
            return 1
        if outcome.status == "failed":
            hr.report_failure(
                NOTIFY_COMMAND,
                f"窗格 {pane} ({kind.name}) 送出 plugin 更新通知失敗：{outcome.detail}",
            )
            return 1
        return 0
    except PaneError as exc:
        hr.report_failure(NOTIFY_COMMAND, str(exc))
        return 1
    finally:
        pane_driver.release_schedule(pane)


def run_detached(args: list[str]) -> int:
    """Detached entry point for restarting the caller's own herdr pane."""
    if len(args) != 1 or not args[0]:
        return 1
    pane = args[0]
    try:
        def again(target: str) -> RestartOutcome:
            # 等背景工作的時間可能超過排程記號的過期時間:每試一次就更新記號,別人才不會插隊
            pane_driver.renew_schedule(target)
            return restart_pane(target, wait_for_idle=True, allow_self=True)

        outcome = wait_out_background(
            [again(pane)], again, deadline=time.monotonic() + BACKGROUND_WAIT_LIMIT,
        )[0]
        if outcome.status == "skipped":
            hr.report_failure(COMMAND, f"背景重開窗格 {pane} 已略過：{outcome.detail}")
            return 1
        return 0 if outcome.status == "restarted" else 1
    except PaneError as exc:
        hr.report_failure(COMMAND, str(exc))
        return 1
    finally:
        pane_driver.release_schedule(pane)
