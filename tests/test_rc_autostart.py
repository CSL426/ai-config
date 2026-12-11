"""Tests for herdr Claude Remote Control autostart (config, CLI, hook, detached worker)."""

import io
import json
from pathlib import Path
from unittest.mock import Mock

import pane_fake
import pytest

from ai_config import (
    autoupdate,
    cli_dispatch,
    handoff_restart,
    hooks,
    memory_hooks,
    memory_paths,
    pane_driver,
    paths,
    push_preflight,
    rc_autostart,
    shared_hooks,
)
from ai_config.commands import agents as agents_cmd


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve()
    data_dir = root / "data"
    (data_dir / "claude").mkdir(parents=True)
    claude_home = root / ".claude"
    (claude_home / "sessions").mkdir(parents=True)
    monkeypatch.setattr(paths, "SCRIPT_DIR", data_dir)
    monkeypatch.setattr(memory_paths, "SCRIPT_DIR", data_dir)
    monkeypatch.setattr(paths, "CLAUDE_HOME", claude_home)
    monkeypatch.setattr(memory_paths, "CLAUDE_HOME", claude_home)
    monkeypatch.setattr(hooks, "CLAUDE_HOME", claude_home)
    monkeypatch.setattr(autoupdate, "state_dir", lambda: root / "state")
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    return data_dir


@pytest.fixture
def fake(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> pane_fake.FakeHerdr:
    monkeypatch.setattr(rc_autostart, "RC_TIMEOUT", 2.0)
    monkeypatch.setattr(rc_autostart, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(handoff_restart, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(handoff_restart, "TURN_LIMIT", 5.0)
    return pane_fake.install(monkeypatch)


def test_settings_default_off_roundtrip_and_push_scope(isolated: Path) -> None:
    assert rc_autostart.enabled(isolated) is False
    assert not rc_autostart.settings_path(isolated).exists()

    assert rc_autostart.set_enabled(True, isolated) is True
    assert rc_autostart.enabled(isolated) is True
    raw = json.loads(rc_autostart.settings_path(isolated).read_text(encoding="utf-8"))
    assert raw == {"remote_control": "always"}
    assert push_preflight._paths_outside(["claude/remote-control.json"], ["claude"]) == []

    assert rc_autostart.set_enabled(False, isolated) is False
    assert rc_autostart.enabled(isolated) is False
    raw = json.loads(rc_autostart.settings_path(isolated).read_text(encoding="utf-8"))
    assert raw == {"remote_control": "off"}


def test_settings_refuses_missing_claude_dir_and_symlinks(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    empty_repo = root / "empty"
    empty_repo.mkdir()
    with pytest.raises(RuntimeError, match="claude"):
        rc_autostart.set_enabled(True, empty_repo)

    (empty_repo / "claude").mkdir()
    outside = root / "outside.json"
    outside.write_text('{"remote_control": "always"}\n', encoding="utf-8")
    target = rc_autostart.settings_path(empty_repo)
    try:
        target.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    assert rc_autostart.enabled(empty_repo) is False
    with pytest.raises(RuntimeError, match="reparse point"):
        rc_autostart.set_enabled(True, empty_repo)


def test_agents_rc_cli_enable_disable_status_and_help(
    isolated: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert agents_cmd.run_agents(["rc", "--help"]) == 0
    assert "agents rc [status|enable|disable]" in capsys.readouterr().out

    assert agents_cmd.run_agents(["rc"]) == 0
    assert "未啟用" in capsys.readouterr().out

    assert agents_cmd.run_agents(["rc", "enable"]) == 0
    out = capsys.readouterr().out
    assert "已啟用" in out and "SessionStart" in out
    assert rc_autostart.enabled(isolated) is True

    assert agents_cmd.run_agents(["rc", "status"]) == 0
    assert "remote_control: always" in capsys.readouterr().out

    assert agents_cmd.run_agents(["rc", "disable"]) == 0
    assert "已關閉" in capsys.readouterr().out
    assert rc_autostart.enabled(isolated) is False

    assert agents_cmd.run_agents(["rc", "bogus"]) == 1


def test_maybe_schedule_guards_and_once_per_pane_instance(
    isolated: Path, fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane = fake.add("w1:p5", kind="claude", real="sess-1", session="sess-1")
    spawned: list[tuple[list[str], str]] = []
    monkeypatch.setattr(
        pane_driver, "spawn_detached",
        lambda args, target: spawned.append((args, target)) or target,
    )
    monkeypatch.setattr(rc_autostart, "_cmdline_has_rc", lambda pid: False)

    payload = {"hook_event_name": "SessionStart", "session_id": "sess-1"}

    # Disabled by default -> no schedule.
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p5")
    assert rc_autostart.maybe_schedule(payload, data_dir=isolated) == ""
    assert spawned == []

    rc_autostart.set_enabled(True, isolated)

    # Outside herdr -> no schedule.
    monkeypatch.delenv("HERDR_PANE_ID")
    assert rc_autostart.maybe_schedule(payload, data_dir=isolated) == ""
    assert spawned == []

    # Already has bridgeSessionId -> no schedule.
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p5")
    pane.bridge = "bridge-existing"
    assert rc_autostart.maybe_schedule(payload, data_dir=isolated) == ""
    assert spawned == []

    # Launched with --rc already -> no schedule.
    pane.bridge = ""
    monkeypatch.setattr(rc_autostart, "_cmdline_has_rc", lambda pid: True)
    assert rc_autostart.maybe_schedule(payload, data_dir=isolated) == ""
    monkeypatch.setattr(rc_autostart, "_cmdline_has_rc", lambda pid: False)

    # Foreign child session id (e.g. `claude -p` inside pane) -> no schedule.
    assert rc_autostart.maybe_schedule(
        {"hook_event_name": "SessionStart", "session_id": "child-sess"}, data_dir=isolated,
    ) == ""

    # Eligible Claude pane -> schedules once!
    assert rc_autostart.maybe_schedule(payload, data_dir=isolated) == "w1:p5"
    assert spawned == [(["__rc-autostart", "w1:p5", "sess-1", str(pane.pid)], "w1:p5")]

    # Second SessionStart for the same pane+pid (even after schedule lock freed) -> skipped!
    pane_driver.release_schedule("w1:p5")
    assert rc_autostart.maybe_schedule(payload, data_dir=isolated) == ""
    assert len(spawned) == 1

    # New Claude process (e.g. after reboot/relaunch) in the same pane -> schedules again!
    pane.pid = fake._new_pid()
    pane.real = "sess-2"
    pane.session = "sess-2"
    assert rc_autostart.maybe_schedule(
        {"hook_event_name": "SessionStart", "session_id": "sess-2"}, data_dir=isolated,
    ) == "w1:p5"
    assert len(spawned) == 2
    pane_driver.release_schedule("w1:p5")


def test_maybe_schedule_skips_non_claude_pane_and_busy_schedule(
    isolated: Path, fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rc_autostart.set_enabled(True, isolated)
    fake.add("w1:p2", kind="codex", real="019a0000-0000-7000-8000-000000000001")
    fake.add("w1:p3", kind="claude", real="sess-3", session="sess-3")
    monkeypatch.setattr(rc_autostart, "_cmdline_has_rc", lambda pid: False)
    spawn = Mock()
    monkeypatch.setattr(pane_driver, "spawn_detached", spawn)

    # Codex pane running a child claude hook must never be touched.
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p2")
    assert rc_autostart.maybe_schedule(
        {"hook_event_name": "SessionStart", "session_id": "sess-x"}, data_dir=isolated,
    ) == ""
    spawn.assert_not_called()

    # Pane with an already claimed schedule lock is skipped cleanly.
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p3")
    pane_driver.claim_schedule("w1:p3")
    try:
        assert rc_autostart.maybe_schedule(
            {"hook_event_name": "SessionStart", "session_id": "sess-3"}, data_dir=isolated,
        ) == ""
        spawn.assert_not_called()
    finally:
        pane_driver.release_schedule("w1:p3")


def test_rc_attempt_key_changes_after_herdr_restore_without_pid(isolated, fake, monkeypatch):
    rc_autostart.set_enabled(True, isolated)
    pane = fake.add("w1:p5", kind="claude", real="sess-1", session="sess-1")
    monkeypatch.setenv("HERDR_PANE_ID", pane.id)
    monkeypatch.setattr(rc_autostart.pane_agents, "pane_pid", lambda *args: None)
    monkeypatch.setattr(rc_autostart.pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(rc_autostart.session_naming, "record_of", lambda session: {})
    monkeypatch.setattr(pane_driver, "spawn_detached", lambda args, target: target)
    payload = {"session_id": pane.real}

    assert rc_autostart.maybe_schedule(payload, data_dir=isolated) == pane.id
    pane_driver.release_schedule(pane.id)
    assert rc_autostart.maybe_schedule(payload, data_dir=isolated) == ""

    pane.terminal = "restored-terminal"
    assert rc_autostart.maybe_schedule(payload, data_dir=isolated) == pane.id
    pane_driver.release_schedule(pane.id)


def test_memory_hooks_triggers_rc_autostart_only_on_session_start(
    isolated: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[dict, Path | None]] = []
    monkeypatch.setattr(
        rc_autostart, "maybe_schedule",
        lambda value, data_dir=None: seen.append((value, data_dir)) or "",
    )
    cwd = isolated.parent
    for event in ("SessionStart", "UserPromptSubmit"):
        payload = json.dumps({"hook_event_name": event, "session_id": "s1", "cwd": str(cwd)})
        monkeypatch.setattr("sys.stdin", io.StringIO(payload))
        assert memory_hooks.run([str(isolated)]) == 0
    assert len(seen) == 1
    assert seen[0][0]["hook_event_name"] == "SessionStart"
    assert seen[0][1] == isolated


def test_detached_worker_types_remote_control_and_verifies_banner(
    isolated: Path, fake: pane_fake.FakeHerdr,
) -> None:
    pane = fake.add("w1:p6", kind="claude", real="sess-6", session="sess-6")

    def on_submit(target: pane_fake.Pane, line: str) -> bool:
        if line == "/remote-control":
            target.bridge = "bridge-new"
            return True
        return False

    fake.on_submit = on_submit
    pane_driver.claim_schedule("w1:p6")
    rc = cli_dispatch.main(["__rc-autostart", "w1:p6", "sess-6", str(pane.pid)], lambda: None)
    assert rc == 0
    assert fake.typed_lines("w1:p6") == ["/remote-control"]
    assert not pane_driver._schedule_path("w1:p6").exists()


def test_detached_worker_skips_if_bridge_appears_before_typing(
    isolated: Path, fake: pane_fake.FakeHerdr,
) -> None:
    pane = fake.add("w1:p7", kind="claude", real="sess-7", session="sess-7", bridge="bridge-ready")
    pane_driver.claim_schedule("w1:p7")
    assert rc_autostart.run_detached(["w1:p7", "sess-7", str(pane.pid)]) == 0
    assert fake.typed_lines("w1:p7") == []
    assert not pane_driver._schedule_path("w1:p7").exists()


def test_detached_worker_reports_failure_when_banner_never_appears(
    isolated: Path, fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane = fake.add("w1:p8", kind="claude", real="sess-8", session="sess-8")
    logged: list[tuple[str, str]] = []
    monkeypatch.setattr(shared_hooks, "_log", lambda name, msg: logged.append((name, msg)))

    # Typing /remote-control does not activate bridge -> banner never shows.
    fake.on_submit = lambda target, line: line == "/remote-control"
    pane_driver.claim_schedule("w1:p8")
    assert rc_autostart.run_detached(["w1:p8", "sess-8", str(pane.pid)]) == 1
    assert fake.typed_lines("w1:p8") == ["/remote-control"]
    assert logged and logged[0][0] == rc_autostart.COMMAND
    assert "remote-control is active" in logged[0][1]
    assert any(argv[1:3] == ["notification", "show"] for argv in fake.argv)
    assert not pane_driver._schedule_path("w1:p8").exists()


def test_detached_worker_refuses_draft_and_reports_failure(
    isolated: Path, fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane = fake.add("w1:p9", kind="claude", real="sess-9", session="sess-9", draft="user typing")
    logged: list[tuple[str, str]] = []
    monkeypatch.setattr(shared_hooks, "_log", lambda name, msg: logged.append((name, msg)))

    pane_driver.claim_schedule("w1:p9")
    assert rc_autostart.run_detached(["w1:p9", "sess-9", str(pane.pid)]) == 1
    assert fake.submitted == []
    assert logged and "草稿" in logged[0][1]
    assert not pane_driver._schedule_path("w1:p9").exists()


def test_the_desktop_app_toggles_remote_control(isolated: Path) -> None:
    from ai_config.gui_api import GuiApi
    from ai_config.gui_management import _remote_control_state

    api = GuiApi()
    assert _remote_control_state() == {"enabled": False, "hook": False}

    result = api.set_remote_control(True)
    assert result["code"] == 0
    assert rc_autostart.enabled()
    # 跟 CLI 一樣:沒裝 SessionStart hook 時要說新窗格不會自動開
    assert "SessionStart" in result["output"]
    assert _remote_control_state()["enabled"] is True

    assert api.set_remote_control(False)["code"] == 0
    assert not rc_autostart.enabled()
    assert api.set_remote_control("yes")["error"] == "INVALID_ARGUMENT"
    assert not api._lock.locked()


def test_the_desktop_app_reports_a_broken_remote_control_file(isolated: Path) -> None:
    from ai_config.gui_api import GuiApi

    rc_autostart.settings_path().write_text("[]\n", encoding="utf-8")

    result = GuiApi().set_remote_control(True)

    assert result["code"] == 1
    assert "JSON 物件" in result["output"]
