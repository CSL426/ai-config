"""Tests for `acg agents list|restart`, self-pane detach, failure reminders, and nightly scheduling."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from ai_config import (
    agents_restart,
    autopush,
    autoupdate,
    cli_dispatch,
    memory_hooks,
    messaging,
    nightly,
    pane_agents,
    paths,
    shared_hooks,
)
from ai_config import handoff_restart as hr
from ai_config.commands.agents import run_agents
from ai_config.commands.autoupdate import run_autoupdate


@pytest.fixture(autouse=True)
def _fast_and_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(agents_restart, "IDLE_CHECK_DELAY", 0.0)
    monkeypatch.setattr(agents_restart, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(agents_restart.time, "sleep", lambda s: None)
    monkeypatch.setattr(hr, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(hr, "STATUS_DELAY", 0.0)
    monkeypatch.setattr(hr, "STATUS_KEY_DELAY", 0.0)
    monkeypatch.setattr(hr.time, "sleep", lambda s: None)
    return tmp_path


# --- acg agents list ------------------------------------------------------


def test_agents_list_prints_pane_labels_versions_and_staleness(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_herdr(*args, timeout=10.0, machine=""):
        if args[:2] == ("agent", "list"):
            return {"result": {"agents": [
                {
                    "pane_id": "w1:p1", "agent": "claude", "name": "lead",
                    "agent_status": "idle", "agent_session": {"value": "cl-sess-1"},
                },
                {
                    "pane_id": "w1:p2", "agent": "codex", "name": "coder",
                    "agent_status": "working", "agent_session": None,
                },
                {
                    "pane_id": "w1:p9", "agent": "agy", "name": "helper",
                    "agent_status": "idle", "agent_session": None,
                },
                {"pane_id": "w1:p5", "agent": "shell", "name": "sh", "agent_status": "idle"},
            ]}}
        if args[:2] == ("pane", "list"):
            return {"result": {"panes": [
                {"pane_id": "w1:p1", "label": "Main Lead"},
                {"pane_id": "w1:p9", "label": "Helper Reviewer"},
            ]}}
        return None

    pids = {"w1:p1": 101, "w1:p2": 102, "w1:p9": 109}
    run_vers = {("claude", 101): "2.1.337", ("codex", 102): "0.174.0", ("agy", 109): ""}
    inst_vers = {"claude": "2.1.339", "codex": "0.174.0", "agy": "1.5.26"}
    run_exes = {
        101: "/opt/claude/versions/2.1.337",
        102: "/opt/codex/releases/0.174.0-x86_64-unknown-linux-musl/bin/codex",
        109: "/opt/bin/agy.1796707106.old",
    }
    inst_exes = {
        "claude": "/opt/claude/versions/2.1.339",
        "codex": "/opt/codex/releases/0.174.0-x86_64-unknown-linux-musl/bin/codex",
        "agy": "/opt/bin/agy",
    }

    monkeypatch.setattr(messaging, "_herdr", fake_herdr)
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: pids.get(pane))
    monkeypatch.setattr(
        pane_agents, "session_id",
        lambda agent, pid: (
            pane_agents.herdr_session_id(agent)
            or ("conv-agy-9" if agent.get("agent") == "agy" else "")
        ),
    )
    monkeypatch.setattr(pane_agents, "running_version", lambda kind, pid: run_vers[(kind.name, pid)])
    monkeypatch.setattr(pane_agents, "installed_version", lambda kind: inst_vers[kind.name])
    monkeypatch.setattr(pane_agents, "running_exe", lambda pid: run_exes.get(pid, ""))
    monkeypatch.setattr(pane_agents, "installed_exe", lambda kind: inst_exes[kind.name])

    assert run_agents(["list"]) == 0
    out = capsys.readouterr().out
    assert "Main Lead" in out
    assert "Helper Reviewer" in out
    assert "cl-sess-1" in out
    assert "conv-agy-9" in out
    assert "2.1.337" in out and "2.1.339" in out
    assert "shell" not in out
    items = agents_restart.list_pane_agents()
    assert items is not None
    assert [(i.pane, i.name, i.stale) for i in items] == [
        ("w1:p1", "Main Lead", True),
        ("w1:p2", "coder", False),
        ("w1:p9", "Helper Reviewer", True),
    ]


def test_agents_help_and_dispatch(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_dispatch.main(["agents", "--help"], lambda: None) == 0
    out = capsys.readouterr().out
    assert "Usage:" in out and "agents list | restart" in out


# --- acg agents restart: Claude (+RC), Codex (env), agy -------------------


def test_restart_claude_with_rc_preserves_session_and_bridge_and_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_states = iter([
        {"agent": "claude", "agent_status": "idle", "agent_session": {"value": "cl-1"}},
        {"agent": "claude", "agent_status": "idle", "agent_session": {"value": "cl-1"}},
        {"agent": "claude", "agent_status": "working", "agent_session": {"value": "cl-1"}},
        {},
        {},
        {"agent": "claude", "agent_status": "working", "agent_session": {"value": "cl-1"}},
        {"agent": "claude", "agent_status": "idle", "agent_session": {"value": "cl-1"}},
        {"agent": "claude", "agent_status": "idle", "agent_session": {"value": "cl-1"}},
        {"agent": "claude", "agent_status": "idle", "agent_session": {"value": "cl-1"}},
    ])
    typed: list[str] = []
    resumed = {"done": False}

    monkeypatch.setattr(hr, "_agent", lambda pane: next(agent_states, {
        "agent": "claude", "agent_status": "idle", "agent_session": {"value": "cl-1"},
    }))
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: 202 if resumed["done"] else 101)
    monkeypatch.setattr(
        pane_agents, "claude_session_record",
        lambda pid: {"pid": pid, "sessionId": "cl-1", "bridgeSessionId": "bridge-xyz"},
    )

    def fake_type(pane: str, text: str) -> None:
        typed.append(text)
        if text.startswith("claude -r "):
            resumed["done"] = True

    monkeypatch.setattr(hr, "_type", fake_type)
    monkeypatch.setattr(
        messaging, "_herdr_text",
        lambda *a: (
            "─" * 20 + "\n❯\n" + "─" * 20 + "\nremote-control is active\n"
            if resumed["done"]
            else "─" * 20 + "\n❯\n" + "─" * 20 + "\n"
        ),
    )

    outcome = agents_restart.restart_pane("w1:p1")
    assert outcome.status == "restarted"
    assert typed == ["/exit", "claude -r cl-1 --rc"]


def test_restart_codex_preserves_codex_home_and_sqlite_home_via_status_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = "019a0000-0000-7000-8000-000000000099"
    agent_states = iter([
        {"agent": "codex", "agent_status": "idle"},
        {"agent": "codex", "agent_status": "idle"},
        {"agent": "codex", "agent_status": "done"},
        {"agent": "codex", "agent_status": "done"},
        {"agent": "codex", "agent_status": "working"},
        {"agent": "codex", "agent_status": "idle"},
        {"agent": "codex", "agent_status": "idle"},
        {"agent": "codex", "agent_status": "idle"},
    ])
    typed: list[str] = []

    monkeypatch.setattr(hr, "_agent", lambda pane: next(agent_states, {
        "agent": "codex", "agent_status": "idle",
    }))
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: 404)
    monkeypatch.setattr(
        pane_agents, "codex_env",
        lambda pid: {
            "CODEX_HOME": "/home/user/.codex-work",
            "CODEX_SQLITE_HOME": "/home/user/.codex",
        },
    )
    monkeypatch.setattr(hr, "_codex_status_session", lambda pane: sid)
    monkeypatch.setattr(hr, "_type", lambda pane, text: typed.append(text))
    monkeypatch.setattr(
        messaging, "_herdr_text",
        lambda *a: "› \x1b[2mAsk Codex to do anything\x1b[0m\n  gpt-5.4 · Context 95% left\n",
    )

    outcome = agents_restart.restart_pane("w1:p2")
    assert outcome.status == "restarted"
    assert typed == [
        "/exit",
        f"CODEX_HOME=/home/user/.codex-work CODEX_SQLITE_HOME=/home/user/.codex command codex resume {sid}",
    ]


def test_restart_skips_working_blocked_and_draft_panes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "_type", lambda *a: pytest.fail("must not type into skipped pane"))

    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "claude", "agent_status": "working"})
    out = agents_restart.restart_pane("w1:p1")
    assert out.status == "skipped" and "working" in out.detail

    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "codex", "agent_status": "blocked"})
    out = agents_restart.restart_pane("w1:p2")
    assert out.status == "skipped" and "blocked" in out.detail

    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "agy", "agent_status": "idle"})
    monkeypatch.setattr(
        messaging, "_herdr_text",
        lambda *a: "─" * 20 + "\n> half typed\n" + "─" * 20 + "\n",
    )
    out = agents_restart.restart_pane("w1:p9")
    assert out.status == "skipped" and "草稿" in out.detail


def test_restart_retries_once_and_never_leaves_bare_shell_on_double_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    typed: list[str] = []
    notifications: list = []
    logged: list = []

    agent_states = iter([
        {"agent": "agy", "agent_status": "idle"},
        {"agent": "agy", "agent_status": "idle"},
        {},
        {},
        {"agent": "agy", "agent_status": "idle"},
        {"agent": "agy", "agent_status": "idle"},
        {"agent": "agy", "agent_status": "idle"},
        {},
        {"agent": "agy", "agent_status": "idle"},
        {"agent": "agy", "agent_status": "idle"},
        {},
    ])
    session_returns = iter(["conv-old", "conv-wrong-1", "conv-wrong-2"])

    monkeypatch.setattr(hr, "_agent", lambda pane: next(agent_states, {}))
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: 600)
    monkeypatch.setattr(pane_agents, "session_id", lambda agent, pid: next(session_returns, "conv-wrong"))
    monkeypatch.setattr(
        messaging, "_herdr_text",
        lambda *a: "─" * 20 + "\n>\n" + "─" * 20 + "\n",
    )
    monkeypatch.setattr(hr, "_type", lambda pane, text: typed.append(text))
    monkeypatch.setattr(shared_hooks, "_log", lambda name, msg: logged.append((name, msg)))
    monkeypatch.setattr(hr, "_run", lambda *a: notifications.append(a) or (0, ""))

    outcome = agents_restart.restart_pane("w1:p9")
    assert outcome.status == "failed"
    assert "session id 不符" in outcome.detail
    assert typed.count("agy --conversation=conv-old") == 3
    assert logged and logged[0][0] == "agents-restart"
    assert any(call[:2] == ("notification", "show") for call in notifications)
    assert "w1:p9" in agents_restart.failures()

    memory_hooks._announce_failed_agent_restarts({"hook_event_name": "SessionStart"})
    out = capsys.readouterr().out
    assert "w1:p9" in out and "acg agents restart" in out

    agents_restart.clear_failure("w1:p9")
    assert agents_restart.failures() == {}


def test_self_pane_is_scheduled_in_background_not_exited_in_foreground(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    spawned: list = []
    other_restarted: list = []

    monkeypatch.setattr(
        agents_restart.subprocess, "Popen",
        lambda cmd, **kwargs: spawned.append(cmd),
    )

    real_restart_pane = agents_restart.restart_pane

    def spy_restart(pane: str, **kwargs):
        if pane != "w1:p9":
            other_restarted.append(pane)
            return agents_restart.RestartOutcome(pane, "claude", "restarted", "ok")
        return real_restart_pane(pane, **kwargs)

    monkeypatch.setattr(agents_restart, "restart_pane", spy_restart)

    outcomes = agents_restart.restart_panes(["w1:p9", "w1:p1"])
    assert other_restarted == ["w1:p1"]
    assert [(o.pane, o.status) for o in outcomes] == [
        ("w1:p1", "restarted"),
        ("w1:p9", "scheduled"),
    ]
    assert spawned and spawned[0][-2:] == [agents_restart.COMMAND, "w1:p9"]


def test_dry_run_never_types_exit_or_schedules_detach(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")
    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "agy", "agent_status": "idle"})
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: 700)
    monkeypatch.setattr(pane_agents, "session_id", lambda agent, pid: "conv-dry")
    monkeypatch.setattr(messaging, "_herdr_text", lambda *a: "─" * 20 + "\n>\n" + "─" * 20 + "\n")
    monkeypatch.setattr(hr, "_type", lambda *a: pytest.fail("dry-run must not type"))
    monkeypatch.setattr(
        agents_restart.subprocess, "Popen",
        lambda *a, **k: pytest.fail("dry-run must not spawn"),
    )

    out = agents_restart.restart_pane("w1:p9", dry_run=True)
    assert out.status == "dry_run"
    assert "agy --conversation=conv-dry" in out.detail


# --- autoupdate restart-sessions & nightly hook ---------------------------


def test_autoupdate_restart_sessions_cli_and_nightly_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(autopush, "platform_name", lambda: "linux")
    monkeypatch.setattr(autopush, "_systemctl", Mock(return_value=Mock(returncode=0, stderr="")))
    monkeypatch.setattr(autopush, "forget_missed_runs", lambda timer: None)
    monkeypatch.setattr(autopush, "_claim_slot", lambda hour: None)
    monkeypatch.setattr(paths, "scheduled_command", lambda: ["acg"])

    assert autoupdate.restart_sessions_enabled() is False
    assert run_autoupdate(["restart-sessions", "status"]) == 0
    assert "未啟用" in capsys.readouterr().out

    assert run_autoupdate(["restart-sessions", "enable"]) == 0
    assert autoupdate.restart_sessions_enabled() is True
    assert autoupdate.status()["restart_sessions"] is True

    autoupdate.enable()
    order: list = []
    monkeypatch.setattr(autoupdate, "run", lambda: order.append("update") or 0)

    def fake_subproc(argv, **kwargs):
        order.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(nightly.subprocess, "run", fake_subproc)
    assert nightly.run(12) == 0
    assert order == ["update", ["acg", "agents", "restart", "--stale"]]

    assert run_autoupdate(["restart-sessions", "disable"]) == 0
    assert autoupdate.restart_sessions_enabled() is False
    order.clear()
    assert nightly.run(12) == 0
    assert order == ["update"]


def test_restart_succeeds_on_retry_and_clears_previous_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agents_restart.record_failure("w1:p9", "agy", "previous failure")
    typed: list[str] = []
    agent_states = iter([
        # Pre-check idle x2
        {"agent": "agy", "agent_status": "idle"},
        {"agent": "agy", "agent_status": "idle"},
        # Exit -> gone
        {},
        # Attempt 1: gone -> idle x2 -> session mismatch!
        {},
        {"agent": "agy", "agent_status": "idle"},
        {"agent": "agy", "agent_status": "idle"},
        # Attempt 2: existing agent exits -> gone -> idle x2 -> session matches -> settled idle!
        {"agent": "agy", "agent_status": "idle"},
        {},
        {"agent": "agy", "agent_status": "idle"},
        {"agent": "agy", "agent_status": "idle"},
        {"agent": "agy", "agent_status": "idle"},
    ])
    sessions = iter(["conv-keep", "conv-wrong", "conv-keep"])

    monkeypatch.setattr(hr, "_agent", lambda pane: next(agent_states, {"agent": "agy", "agent_status": "idle"}))
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: 700)
    monkeypatch.setattr(pane_agents, "session_id", lambda agent, pid: next(sessions, "conv-keep"))
    monkeypatch.setattr(messaging, "_herdr_text", lambda *a: "─" * 20 + "\n>\n" + "─" * 20 + "\n")
    monkeypatch.setattr(hr, "_type", lambda pane, text: typed.append(text))

    outcome = agents_restart.restart_pane("w1:p9")
    assert outcome.status == "restarted"
    assert typed == ["/exit", "agy --conversation=conv-keep", "/exit", "agy --conversation=conv-keep"]
    assert "w1:p9" not in agents_restart.failures()


def test_run_detached_restarts_self_pane_and_frees_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[tuple[str, bool, bool]] = []

    def fake_restart(pane: str, *, dry_run: bool = False, wait_for_idle: bool = False, allow_self: bool = False):
        ran.append((pane, wait_for_idle, allow_self))
        return agents_restart.RestartOutcome(pane, "claude", "restarted", "ok")

    lock = agents_restart._lock_path("w1:p9")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    monkeypatch.setattr(agents_restart, "restart_pane", fake_restart)

    assert agents_restart.run_detached(["w1:p9"]) == 0
    assert ran == [("w1:p9", True, True)]
    assert not lock.exists()
    assert agents_restart.run_detached([]) == 1


def test_cli_restart_stale_targets_only_stale_panes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    sample = [
        agents_restart.PaneAgent("w1:p1", "lead", pane_agents.CLAUDE, "s1", 1, "2.1.337", "2.1.339", True, "idle"),
        agents_restart.PaneAgent("w1:p2", "coder", pane_agents.CODEX, "s2", 2, "0.174.0", "0.174.0", False, "idle"),
        agents_restart.PaneAgent("w1:p3", "win", pane_agents.AGY, "", None, "", "1.5.26", None, "idle"),
    ]
    seen_targets: list[list[str]] = []
    monkeypatch.setattr(agents_restart, "list_pane_agents", lambda: sample)
    monkeypatch.setattr(
        agents_restart, "restart_panes",
        lambda panes, dry_run=False: seen_targets.append(list(panes)) or [
            agents_restart.RestartOutcome(p, "claude", "dry_run", "將重開") for p in panes
        ],
    )

    assert run_agents(["restart", "--stale", "--dry-run"]) == 0
    assert seen_targets == [["w1:p1"]]
    assert "將重開" in capsys.readouterr().out
