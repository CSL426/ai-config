"""Tests for `acg agents list|restart`, self-pane detach, failure reminders, and nightly scheduling."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pane_fake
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
    pane_driver,
    paths,
    shared_hooks,
)
from ai_config.commands.agents import run_agents
from ai_config.commands.autoupdate import run_autoupdate


@pytest.fixture(autouse=True)
def _fast_and_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    # 開發機可能開著 agents rc,重開指令就會多 --rc
    monkeypatch.setattr(paths, "SCRIPT_DIR", tmp_path / "data")
    return tmp_path


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Listing tests answer herdr through messaging._herdr stubs."""
    pane_fake.route_driver_through_messaging(monkeypatch)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> pane_fake.FakeHerdr:
    return pane_fake.install(monkeypatch)


# --- acg agents list ------------------------------------------------------


def test_agents_list_prints_pane_labels_versions_and_staleness(
    listing: None,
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


def test_self_pane_is_scheduled_in_background_not_exited_in_foreground(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")
    monkeypatch.setenv("HERDR_SOCKET_PATH", "/x.sock")
    spawned: list = []
    other_restarted: list = []
    # 這台有沒有 /proc 不是這題要測的(沒有 /proc 的情況另有測試)
    monkeypatch.setattr(agents_restart.pane_agents, "_is_proc_available", lambda root: True)

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: spawned.append(cmd))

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
    def update(*, scheduled):
        assert scheduled
        order.append("update")
        return 0

    monkeypatch.setattr(autoupdate, "run", update)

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


def test_run_detached_restarts_self_pane_and_frees_lock(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[tuple[str, bool, bool]] = []

    def fake_restart(pane: str, *, dry_run: bool = False, wait_for_idle: bool = False, allow_self: bool = False):
        ran.append((pane, wait_for_idle, allow_self))
        return agents_restart.RestartOutcome(pane, "claude", "restarted", "ok")

    pane_driver.claim_schedule("w1:p9")
    lock = pane_driver._schedule_path("w1:p9")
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
        lambda panes, dry_run=False, **_kw: seen_targets.append(list(panes)) or [
            agents_restart.RestartOutcome(p, "claude", "dry_run", "將重開") for p in panes
        ],
    )

    assert run_agents(["restart", "--stale", "--dry-run"]) == 0
    assert seen_targets == [["w1:p1"]]
    assert "將重開" in capsys.readouterr().out


@pytest.mark.parametrize("bad_name", ["", "UpperCase", "-flag", "1starts-digit", "has space", "a" * 33])
def test_restore_agent_name_ignores_invalid_herdr_names(
    monkeypatch: pytest.MonkeyPatch, bad_name: str,
) -> None:
    assert agents_restart._valid_agent_name({"name": bad_name}) == ""
    monkeypatch.setattr(pane_driver, "run", lambda *a, **k: pytest.fail("must not rename invalid name"))
    agents_restart._restore_agent_name("w1:p4", bad_name)


def test_current_self_pane_uses_codex_resolver_when_codex_thread_env_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w4:p4")
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "019a0000-0000-7000-8000-000000000055")
    monkeypatch.setattr(
        pane_agents, "resolve_codex_pane",
        lambda thread, fallback_pane="": "w1:p1G" if thread.endswith("0055") else "",
    )
    assert agents_restart._current_self_pane() == "w1:p1G"


def test_agents_list_verifies_codex_rollout_cwd_and_marks_mismatch_as_question_mark(
    listing: None,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    sid_ok = "019a0000-0000-7000-8000-000000000101"
    sid_bad = "019a0000-0000-7000-8000-000000000102"
    sid_missing = "019a0000-0000-7000-8000-000000000103"
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_c = tmp_path / "proj-c"
    proj_a.mkdir()
    proj_b.mkdir()
    proj_c.mkdir()
    codex_home = tmp_path / ".codex"
    sess_dir = codex_home / "sessions" / "2026" / "12" / "08"
    sess_dir.mkdir(parents=True)
    for sid, cwd in ((sid_ok, proj_a), (sid_bad, proj_b)):
        (sess_dir / f"rollout-2026-12-08T17-00-00-{sid}.jsonl").write_text(
            f'{{"type":"session_meta","payload":{{"id":"{sid}","cwd":"{cwd.as_posix()}"}}}}\n',
            encoding="utf-8",
        )

    def fake_herdr(*args, **kw):
        if args[:2] == ("agent", "list"):
            return {"result": {"agents": [
                {
                    "pane_id": "w1:p1", "agent": "codex", "agent_status": "idle",
                    "cwd": str(proj_a), "agent_session": {"value": sid_ok},
                },
                {
                    "pane_id": "w4:p4", "agent": "codex", "agent_status": "idle",
                    "cwd": str(proj_c), "agent_session": {"value": sid_bad},
                },
                {
                    "pane_id": "w4:p5", "agent": "codex", "agent_status": "idle",
                    "cwd": str(proj_c), "agent_session": {"value": sid_missing},
                },
                {
                    "pane_id": "w4:p6", "agent": "codex", "agent_status": "idle",
                    "cwd": str(proj_c),
                },
            ]}}
        if args[:2] == ("pane", "list"):
            return {"result": {"panes": []}}
        return None

    monkeypatch.setattr(messaging, "_herdr", fake_herdr)
    monkeypatch.setattr(messaging, "_herdr_run", lambda *a, **k: pytest.fail("agents list must never type"))
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: 500)
    monkeypatch.setattr(pane_agents, "codex_env", lambda pid, **k: {"CODEX_HOME": str(codex_home)})
    monkeypatch.setattr(pane_agents, "running_version", lambda kind, pid: "0.174.0")
    monkeypatch.setattr(pane_agents, "installed_version", lambda kind: "0.174.0")
    monkeypatch.setattr(pane_agents, "running_exe", lambda pid: "/bin/codex")
    monkeypatch.setattr(pane_agents, "installed_exe", lambda kind: "/bin/codex")

    items = agents_restart.list_pane_agents()
    assert items is not None
    assert [(i.pane, i.session_id) for i in items] == [
        ("w1:p1", sid_ok),
        ("w4:p4", "?"),
        ("w4:p5", "?"),
        ("w4:p6", ""),
    ]
    assert run_agents(["list"]) == 0
    out = capsys.readouterr().out
    assert sid_ok in out
    assert sid_bad not in out
    assert sid_missing not in out

def test_agents_list_shows_question_mark_when_two_codex_panes_share_a_directory(
    listing: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 同目錄兩格 Codex:rollout cwd 驗證分不出 herdr 的值屬於哪一格(t2)
    sid = "019a0000-0000-7000-8000-000000000111"
    proj = tmp_path / "proj"
    proj.mkdir()
    codex_home = tmp_path / ".codex"
    sess_dir = codex_home / "sessions" / "2026" / "12" / "08"
    sess_dir.mkdir(parents=True)
    (sess_dir / f"rollout-2026-12-08T17-00-00-{sid}.jsonl").write_text(
        f'{{"type":"session_meta","payload":{{"id":"{sid}","cwd":"{proj.as_posix()}"}}}}\n',
        encoding="utf-8",
    )
    agents = [
        {"pane_id": p, "agent": "codex", "agent_status": "idle", "cwd": str(proj),
         "agent_session": {"value": sid}}
        for p in ("w1:pA", "w1:pB")
    ]
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agents": agents}} if a[:2] == ("agent", "list")
        else {"result": {"panes": []}},
    )
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: 500)
    monkeypatch.setattr(pane_agents, "codex_env", lambda pid, **k: {"CODEX_HOME": str(codex_home)})
    for name, value in (("running_version", ""), ("installed_version", ""), ("running_exe", ""),
                        ("installed_exe", "")):
        monkeypatch.setattr(pane_agents, name, lambda *a, _v=value, **k: _v)

    items = agents_restart.list_pane_agents()
    assert items is not None
    assert [i.session_id for i in items] == ["?", "?"]


# --- restart flows against a fake herdr -----------------------------------


def _resumes(fake: pane_fake.FakeHerdr, pane: str) -> list[str]:
    return [
        line for line in fake.typed_lines(pane)
        if line.startswith(("claude ", "agy ")) or "codex resume" in line
    ]


def test_restart_claude_with_rc_keeps_session_and_bridge(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1", bridge="bridge-xyz")

    outcome = agents_restart.restart_pane("w1:p1")

    assert outcome.status == "restarted", outcome.detail
    assert fake.typed_lines("w1:p1") == ["/exit", "claude -r cl-1 --rc"]


def test_restart_codex_reads_status_and_keeps_codex_home_and_sqlite_home(
    fake: pane_fake.FakeHerdr, tmp_path: Path,
) -> None:
    sid = "019a0000-0000-7000-8000-000000000099"
    env = {"CODEX_HOME": str(tmp_path / ".codex-work"), "CODEX_SQLITE_HOME": str(tmp_path / ".codex")}
    pane = fake.add("w1:p2", kind="codex", status="done", real=sid, env=dict(env))

    outcome = agents_restart.restart_pane("w1:p2")

    assert outcome.status == "restarted", outcome.detail
    resume = pane_agents.CODEX.resume_command(
        sid, home=env["CODEX_HOME"], sqlite_home=env["CODEX_SQLITE_HOME"],
    )
    # 退出前用 /status 確認身分,接回後再用 /status 驗證
    assert fake.typed_lines("w1:p2") == ["/status", "/exit", resume, "/status"]
    assert pane.env == env


def test_restart_codex_resumes_the_real_thread_when_herdr_names_another(
    fake: pane_fake.FakeHerdr, tmp_path: Path,
) -> None:
    sid_wrong = "019a0000-0000-7000-8000-000000000201"
    sid_real = "019a0000-0000-7000-8000-000000000202"
    home = str(tmp_path / ".codex")
    fake.add("w4:p4", kind="codex", real=sid_real, session=sid_wrong, env={"CODEX_HOME": home})

    dry = agents_restart.restart_pane("w4:p4", dry_run=True)
    assert dry.status == "dry_run" and sid_wrong not in dry.detail
    assert fake.typed == []

    outcome = agents_restart.restart_pane("w4:p4")
    assert outcome.status == "restarted" and sid_real in outcome.detail
    assert _resumes(fake, "w4:p4") == [pane_agents.CODEX.resume_command(sid_real, home=home)]


def test_restart_skips_working_blocked_and_draft_panes(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p1", kind="claude", status="working", real="s1", session="s1")
    fake.add("w1:p2", kind="codex", status="blocked", real="s2")
    fake.add("w1:p9", kind="agy", real="s9", draft="half typed")

    assert "working" in agents_restart.restart_pane("w1:p1").detail
    assert "blocked" in agents_restart.restart_pane("w1:p2").detail
    out = agents_restart.restart_pane("w1:p9")
    assert out.status == "skipped" and "草稿" in out.detail
    assert fake.submitted == []


def test_restart_retries_once_and_never_leaves_a_bare_shell(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    logged: list = []
    monkeypatch.setattr(shared_hooks, "_log", lambda name, msg: logged.append((name, msg)))
    pane = fake.add("w1:p9", kind="agy", real="conv-old")

    def submit(target: pane_fake.Pane, line: str) -> bool:
        if line.startswith("agy --conversation="):
            pane_fake.default_submit(fake, target, line)
            target.real = "conv-wrong"   # 接回的是別段對話
            return True
        return False

    fake.on_submit = submit
    outcome = agents_restart.restart_pane("w1:p9")

    assert outcome.status == "failed" and "session id 不符" in outcome.detail
    assert _resumes(fake, "w1:p9") == ["agy --conversation=conv-old"] * 2
    assert pane.kind == "agy"
    assert logged and logged[0][0] == "agents-restart"
    assert any(argv[1:3] == ["notification", "show"] for argv in fake.argv)
    assert "w1:p9" in agents_restart.failures()

    memory_hooks._announce_failed_agent_restarts({"hook_event_name": "SessionStart"})
    out = capsys.readouterr().out
    assert "w1:p9" in out and "acg agents restart" in out

    agents_restart.clear_failure("w1:p9")
    assert agents_restart.failures() == {}


def test_a_failure_of_a_closed_pane_stops_being_announced(
    fake: pane_fake.FakeHerdr, capsys: pytest.CaptureFixture[str],
) -> None:
    """2026-12-29: four panes closed for a week were still announced at every start."""
    fake.add("w1:p9", kind="agy", real="conv")
    old = {"when": "2026-12-12T20:18:50+00:00", "kind": "codex", "reason": "草稿"}
    agents_restart._save_failures({"w1:p9": old, "w6:p2": old})
    agents_restart.record_failure("w8:pE", "codex", "剛剛才失敗")
    start = {"hook_event_name": "SessionStart"}

    fake.down = True
    memory_hooks._announce_failed_agent_restarts(start)
    assert "w6:p2" in capsys.readouterr().out

    fake.down = False
    memory_hooks._announce_failed_agent_restarts(start)
    out = capsys.readouterr().out
    assert "w1:p9" in out and "w8:pE" in out and "w6:p2" not in out
    assert set(agents_restart.failures()) == {"w1:p9", "w8:pE"}


def test_restart_succeeds_on_retry_and_clears_previous_failure(fake: pane_fake.FakeHerdr) -> None:
    agents_restart.record_failure("w1:p9", "agy", "previous failure")
    fake.add("w1:p9", kind="agy", real="conv-keep")
    attempts = {"n": 0}

    def submit(target: pane_fake.Pane, line: str) -> bool:
        if line.startswith("agy --conversation="):
            attempts["n"] += 1
            pane_fake.default_submit(fake, target, line)
            if attempts["n"] == 1:
                target.real = "conv-wrong"
            return True
        return False

    fake.on_submit = submit
    outcome = agents_restart.restart_pane("w1:p9")

    assert outcome.status == "restarted", outcome.detail
    assert fake.typed_lines("w1:p9") == [
        "/exit", "agy --conversation=conv-keep", "/exit", "agy --conversation=conv-keep",
    ]
    assert "w1:p9" not in agents_restart.failures()


def test_ensure_not_bare_shell_does_not_type_into_a_running_agent(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p2", kind="codex", status="done", real="s1")
    agents_restart._ensure_not_bare_shell("w1:p2", "command codex resume s1", 99)
    assert fake.typed == []


def test_dry_run_never_types_exit_or_schedules_detach(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")
    fake.add("w1:p9", kind="agy", real="conv-dry")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("dry-run must not spawn"))

    out = agents_restart.restart_pane("w1:p9", dry_run=True)
    assert out.status == "dry_run"
    assert "agy --conversation=conv-dry" in out.detail
    assert fake.typed == []


def test_restart_restores_herdr_agent_name_after_exit(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p4", kind="claude", real="cl-9", session="cl-9", name="model-eval-benchmark-1")

    def submit(target: pane_fake.Pane, line: str) -> bool:
        if line == "/exit":
            pane_fake.default_submit(fake, target, line)
            target.name = ""   # herdr 在 agent 離開時清掉名字
            return True
        return False

    fake.on_submit = submit
    outcome = agents_restart.restart_pane("w1:p4")

    assert outcome.status == "restarted", outcome.detail
    assert pane.name == "model-eval-benchmark-1"


def test_restart_claude_forces_rc_when_rc_autostart_enabled(
    fake: pane_fake.FakeHerdr, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import rc_autostart

    data_dir = tmp_path / "data"
    (data_dir / "claude").mkdir(parents=True)
    rc_autostart.set_enabled(True, data_dir)
    monkeypatch.setattr(rc_autostart, "enabled", lambda d=None: True)

    pane = fake.add("w1:p1", kind="claude", real="cl-norc", session="cl-norc")

    dry = agents_restart.restart_pane("w1:p1", dry_run=True)
    assert dry.status == "dry_run"
    assert "claude -r cl-norc --rc" in dry.detail

    outcome = agents_restart.restart_pane("w1:p1")
    assert outcome.status == "restarted", outcome.detail
    assert fake.typed_lines("w1:p1") == ["/exit", "claude -r cl-norc --rc"]
    assert pane.bridge


def test_restart_claude_fails_if_forced_rc_does_not_establish_bridge(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import rc_autostart

    monkeypatch.setattr(rc_autostart, "enabled", lambda d=None: True)
    fake.add("w1:p1", kind="claude", real="cl-failrc", session="cl-failrc")

    def submit_no_bridge(target: pane_fake.Pane, line: str) -> bool:
        if line.startswith("claude -r "):
            pane_fake.default_submit(fake, target, line)
            target.bridge = ""  # simulate --rc failing to connect
            return True
        return False

    fake.on_submit = submit_no_bridge
    outcome = agents_restart.restart_pane("w1:p1")
    assert outcome.status == "failed"
    assert "未取得 bridgeSessionId" in outcome.detail
    assert "remote-control is active" in outcome.detail


def _native_agy(monkeypatch: pytest.MonkeyPatch, lock: str) -> None:
    """A Windows-like host: no /proc, herdr names the agy process, the OS names its lock."""
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind, **_kw: 4242)
    monkeypatch.setattr(
        pane_agents, "agy_presence_session", lambda pid, **_kw: lock if pid == 4242 else "",
    )
    monkeypatch.setattr(
        agents_restart.pane_driver, "process_info",
        lambda pane: {"shell_pid": 77, "foreground_process_group_id": 4242},
    )
    monkeypatch.setattr(agents_restart, "_identity", lambda pane, agent, kind, pid: lock)


def test_native_agy_is_restartable_when_the_os_names_its_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _native_agy(monkeypatch, "conv-live")

    pid = agents_restart._native_restart_target("w1:p3", {"agent": "agy"}, pane_agents.AGY)

    assert pid == 4242


def test_native_agy_stays_refused_when_no_conversation_can_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _native_agy(monkeypatch, "")

    with pytest.raises(agents_restart.PaneError, match="presence lock"):
        agents_restart._native_restart_target("w1:p3", {"agent": "agy"}, pane_agents.AGY)


def test_native_agy_without_a_foreground_process_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _native_agy(monkeypatch, "conv-live")
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind, **_kw: None)

    with pytest.raises(agents_restart.PaneError, match="agy 前景行程"):
        agents_restart._native_restart_target("w1:p3", {"agent": "agy"}, pane_agents.AGY)


def test_native_codex_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)

    with pytest.raises(agents_restart.PaneError, match="CODEX_HOME"):
        agents_restart._native_restart_target("w1:p2", {"agent": "codex"}, pane_agents.CODEX)


def test_cli_restart_stale_warns_when_staleness_unknown_without_proc(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    sample = [
        agents_restart.PaneAgent("w1:p1", "lead", pane_agents.CLAUDE, "s1", None, "", "2.1.339", None, "idle"),
    ]
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(agents_restart, "list_pane_agents", lambda: sample)

    code = run_agents(["restart", "--stale"])
    captured = capsys.readouterr()
    assert code == 2
    assert "/proc" in captured.out + captured.err
    assert "沒有需要重開" not in captured.out + captured.err


def test_autoupdate_restart_sessions_enable_warns_without_proc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)

    assert run_autoupdate(["restart-sessions", "enable"]) == 0
    captured = capsys.readouterr()
    assert "/proc" in captured.out + captured.err


def test_nightly_records_warning_step_when_restart_sessions_cannot_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(autopush, "platform_name", lambda: "linux")
    monkeypatch.setattr(autopush, "_systemctl", Mock(return_value=Mock(returncode=0, stderr="")))
    monkeypatch.setattr(autopush, "forget_missed_runs", lambda timer: None)
    monkeypatch.setattr(autopush, "_claim_slot", lambda hour: None)
    monkeypatch.setattr(paths, "scheduled_command", lambda: ["acg"])

    autoupdate.enable()
    autoupdate.set_restart_sessions(True)
    monkeypatch.setattr(autoupdate, "run", lambda *, scheduled: 0)
    monkeypatch.setattr(
        nightly.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 2),
    )

    assert nightly.run(12) == 0
    last = autoupdate.last_run()
    assert last is not None
    restart_steps = [s for s in last["steps"] if s.name == "重開舊版 agent 窗格"]
    assert len(restart_steps) == 1
    assert restart_steps[0].ok and restart_steps[0].warn
    assert restart_steps[0] in autoupdate.failures()[1]


def test_cli_restart_stale_warns_when_every_pane_staleness_is_unknown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    sample = [
        agents_restart.PaneAgent("w1:p1", "lead", pane_agents.CLAUDE, "s1", 10, "", "", None, "idle"),
        agents_restart.PaneAgent("w1:p2", "coder", pane_agents.CODEX, "s2", 20, "", "", None, "idle"),
    ]
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: True)
    monkeypatch.setattr(agents_restart, "list_pane_agents", lambda: sample)

    assert run_agents(["restart", "--stale"]) == 2
    out = capsys.readouterr().out
    assert "無法判斷" in out
    assert "沒有需要重開" not in out


def test_nightly_records_failure_step_when_restart_sessions_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(autopush, "platform_name", lambda: "linux")
    monkeypatch.setattr(autopush, "_systemctl", Mock(return_value=Mock(returncode=0, stderr="")))
    monkeypatch.setattr(autopush, "forget_missed_runs", lambda timer: None)
    monkeypatch.setattr(autopush, "_claim_slot", lambda hour: None)
    monkeypatch.setattr(paths, "scheduled_command", lambda: ["acg"])

    autoupdate.enable()
    autoupdate.set_restart_sessions(True)
    monkeypatch.setattr(autoupdate, "run", lambda *, scheduled: 0)
    monkeypatch.setattr(
        nightly.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1),
    )

    assert nightly.run(12) == 1
    last = autoupdate.last_run()
    assert last is not None
    restart_steps = [s for s in last["steps"] if s.name == "重開舊版 agent 窗格"]
    assert len(restart_steps) == 1
    assert not restart_steps[0].ok
    assert restart_steps[0] in autoupdate.failures()[1]


# --- Claude with background work: wait it out, never stop it --------------


def _finish_background_after(
    monkeypatch: pytest.MonkeyPatch, fake: pane_fake.FakeHerdr, pane: pane_fake.Pane, seconds: float,
) -> None:
    """The background work in `pane` ends `seconds` from now (fake clock)."""
    done_at = fake.clock.now + seconds

    def sleep(step: float) -> None:
        fake.clock.sleep(step)
        if fake.clock.now >= done_at:
            pane.background = []

    monkeypatch.setattr(agents_restart.time, "sleep", sleep)


def test_restart_with_a_background_shell_is_skipped_not_failed(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1", background=["shell · sleep 300"])
    pid = pane.pid

    outcome = agents_restart.restart_pane("w1:p1")

    assert outcome.status == "skipped" and outcome.background, outcome.detail
    assert "背景工作" in outcome.detail
    # 狀態列看得出來就不打 /exit:確認框跳出來也只會被取消
    assert fake.typed == [] and fake.keys == []
    assert pane.kind == "claude" and pane.pid == pid and pane.status == "idle"
    assert pane.background == ["shell · sleep 300"]
    assert "w1:p1" not in agents_restart.failures()


def test_restart_waits_for_background_work_and_then_restarts(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1", background=["shell · sleep 300"])
    _finish_background_after(monkeypatch, fake, pane, 150)
    said: list[str] = []

    outcomes = agents_restart.restart_panes(["w1:p1"], on_wait=said.append)

    assert [(o.pane, o.status) for o in outcomes] == [("w1:p1", "restarted")], outcomes
    assert fake.typed_lines("w1:p1") == ["/exit", "claude -r cl-1"]
    assert said and "w1:p1" in said[0] and "不會停掉背景工作" in said[0]


def test_background_subagents_are_retried_each_minute(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 背景子代理不會出現在狀態列的 shell 計數裡:每分鐘再問一次,做完就重開
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1", background=["agent · explore"])
    _finish_background_after(monkeypatch, fake, pane, 150)

    outcomes = agents_restart.restart_panes(["w1:p1"])

    assert outcomes[0].status == "restarted", outcomes[0].detail
    assert fake.typed_lines("w1:p1") == ["/exit", "/exit", "/exit", "/exit", "claude -r cl-1"]
    assert [key for _p, key in fake.keys].count("Escape") == 3


def test_background_work_that_never_ends_is_skipped_and_reported(
    fake: pane_fake.FakeHerdr, capsys: pytest.CaptureFixture[str],
) -> None:
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1", background=["shell · npm run dev"])

    assert run_agents(["restart", "w1:p1"]) == 0

    out = capsys.readouterr()
    text = out.out + out.err
    assert "略過 w1:p1 (claude)" in text and "背景工作還在跑" in text and "沒有被停掉" in text
    assert fake.typed == []
    assert pane.kind == "claude" and pane.background == ["shell · npm run dev"]
    assert "w1:p1" not in agents_restart.failures()


def test_run_detached_waits_out_background_work_in_its_own_pane(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")
    pane = fake.add("w1:p9", kind="claude", real="cl-9", session="cl-9", background=["shell · sleep 300"])
    _finish_background_after(monkeypatch, fake, pane, 200)
    pane_driver.claim_schedule("w1:p9")
    renewed: list[str] = []
    real_renew = pane_driver.renew_schedule
    monkeypatch.setattr(pane_driver, "renew_schedule", lambda p: renewed.append(p) or real_renew(p))

    assert agents_restart.run_detached(["w1:p9"]) == 0

    assert _resumes(fake, "w1:p9") == ["claude -r cl-9"]
    assert len(renewed) >= 2
    assert not pane_driver._schedule_path("w1:p9").exists()
