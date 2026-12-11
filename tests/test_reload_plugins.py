"""Tests for Gap 9: refreshing idle herdr sessions after acg plugin updates."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pane_fake
import pytest

from ai_config import (
    agents_restart,
    autopush,
    autoupdate,
    claude_plugin,
    cli_dispatch,
    nightly,
    pane_agents,
    pane_driver,
    paths,
)
from ai_config.commands import update
from ai_config.commands.agents import run_agents
from ai_config.commands.autoupdate import run_autoupdate
from ai_config.completion import render_completion
from ai_config.gui_api import GuiApi
from ai_config.guide import render_guide
from ai_config.locking import exclusive_lock

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(paths, "SCRIPT_DIR", tmp_path / "data")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> pane_fake.FakeHerdr:
    return pane_fake.install(monkeypatch)


def test_reload_plugins_claude_sends_slash_reload_plugins_via_pane_driver(
    fake: pane_fake.FakeHerdr,
) -> None:
    p = fake.add("w1:p1", kind="claude", status="idle", session="sess-c1", real="sess-c1", name="lead")
    old_pid = p.pid

    outcomes = agents_restart.reload_plugin_panes()

    assert outcomes is not None
    assert len(outcomes) == 1
    assert outcomes[0].pane == "w1:p1"
    assert outcomes[0].kind == "claude"
    assert outcomes[0].status == "reloaded"
    assert fake.typed_lines("w1:p1") == ["/reload-plugins"]
    assert p.pid == old_pid
    assert p.real == "sess-c1"


def test_reload_plugins_codex_and_agy_use_restart_pane_preserving_session(
    fake: pane_fake.FakeHerdr,
) -> None:
    tid = "01a25546-1111-7111-8111-0d01f4b0aaaa"
    codex = fake.add(
        "w1:p2",
        kind="codex",
        status="idle",
        real=tid,
        env={"CODEX_HOME": "/home/u/.codex-work", "CODEX_SQLITE_HOME": "/var/codex-sq"},
    )
    agy = fake.add("w1:p3", kind="agy", status="idle", session="conv-agy-1", real="conv-agy-1")

    outcomes = agents_restart.reload_plugin_panes()

    assert outcomes is not None
    by_pane = {o.pane: o for o in outcomes}
    assert by_pane["w1:p2"].status == "restarted"
    assert by_pane["w1:p2"].kind == "codex"
    assert codex.real == tid
    assert codex.env == {"CODEX_HOME": "/home/u/.codex-work", "CODEX_SQLITE_HOME": "/var/codex-sq"}
    assert any(f"codex resume {tid}" in line for line in fake.typed_lines("w1:p2"))

    assert by_pane["w1:p3"].status == "restarted"
    assert by_pane["w1:p3"].kind == "agy"
    assert agy.real == "conv-agy-1"
    assert fake.typed_lines("w1:p3") == ["/exit", "agy --conversation=conv-agy-1"]


def test_reload_plugins_defers_working_and_draft_and_skips_blocked_and_self(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p1", kind="claude", status="working", session="s1", real="s1")
    fake.add("w1:p2", kind="codex", status="blocked", real="01a25546-2222-7222-8222-0d01f4b0bbbb")
    fake.add("w1:p3", kind="claude", status="idle", session="s3", real="s3", draft="unfinished note")
    fake.add("w1:p4", kind="agy", status="idle", session="s4", real="s4", draft="half typed")
    fake.add("w1:p9", kind="claude", status="idle", session="self-s", real="self-s")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")
    monkeypatch.setattr(
        agents_restart, "schedule_self_restart",
        lambda pane: pytest.fail("reload-plugins must skip caller pane, never schedule restart"),
    )
    spawned: list[tuple[list[str], str]] = []
    monkeypatch.setattr(
        pane_driver, "spawn_detached",
        lambda args, pane: spawned.append((list(args), pane)) or pane,
    )
    monkeypatch.setattr(
        claude_plugin, "installed_plugin_versions",
        lambda: {"claude": "1.0.180", "codex": {}, "agy": "1.0.180"},
    )

    outcomes = agents_restart.reload_plugin_panes()

    assert outcomes is not None
    by_pane = {o.pane: o for o in outcomes}
    assert by_pane["w1:p1"].status == "scheduled" and "working" in by_pane["w1:p1"].detail
    assert by_pane["w1:p2"].status == "skipped" and "blocked" in by_pane["w1:p2"].detail
    assert by_pane["w1:p3"].status == "scheduled" and "草稿" in by_pane["w1:p3"].detail
    assert by_pane["w1:p4"].status == "scheduled" and "草稿" in by_pane["w1:p4"].detail
    assert by_pane["w1:p9"].status == "skipped" and "目前所在窗格" in by_pane["w1:p9"].detail
    assert [pane for _args, pane in spawned] == ["w1:p1", "w1:p3", "w1:p4"]
    assert spawned[0][0][:4] == [agents_restart.NOTIFY_COMMAND, "w1:p1", "claude", "1.0.180"]
    assert fake.typed == []
    assert fake.keys == []


def test_reload_plugins_wait_notifies_busy_and_draft_via_acg_msg_herdr_path(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p_idle = fake.add("w1:p1", kind="claude", status="idle", session="s1", real="s1")
    p_busy = fake.add("w1:p2", kind="claude", status="working", session="s2", real="s2")
    p_draft_codex = fake.add(
        "w1:p3", kind="codex", status="idle",
        real="01a25546-6666-7666-8666-0d01f4b0ffff", draft="user typing...",
    )
    p_draft_agy = fake.add("w1:p4", kind="agy", status="idle", session="conv-4", real="conv-4", draft="wip")
    monkeypatch.setattr(
        claude_plugin, "installed_plugin_versions",
        lambda: {"claude": "1.0.180", "codex": {"/h/.codex": "1.0.180"}, "agy": "1.0.180"},
    )

    real_sleep = fake.clock.sleep
    wait_ticks = 0

    def advance(seconds: float) -> None:
        nonlocal wait_ticks
        real_sleep(seconds)
        if fake.typed_lines("w1:p1"):
            wait_ticks += 1
            if wait_ticks == 3:
                p_busy.status = "idle"
                p_draft_codex.draft = ""
                p_draft_agy.draft = ""

    monkeypatch.setattr(agents_restart.time, "sleep", advance)

    outcomes = agents_restart.reload_plugin_panes(wait=True, wait_limit=60.0)

    assert outcomes is not None
    by_pane = {o.pane: o for o in outcomes}
    assert by_pane[p_idle.id].status == "reloaded"
    assert fake.typed_lines("w1:p1") == ["/reload-plugins"]

    # Claude 能自己執行斜線指令:等它閒下來直接打 /reload-plugins,不是傳一則請它執行的訊息
    assert by_pane["w1:p2"].status == "reloaded"
    assert fake.typed_lines("w1:p2") == ["/reload-plugins"]

    assert by_pane["w1:p3"].status == "notified"
    codex_lines = fake.typed_lines("w1:p3")
    assert len(codex_lines) == 1
    assert "[acg 訊息 #" in codex_lines[0]
    assert "acg plugin 已更新到 1.0.180" in codex_lines[0]
    assert "agents restart w1:p3" in codex_lines[0]

    assert by_pane["w1:p4"].status == "notified"
    agy_lines = fake.typed_lines("w1:p4")
    assert len(agy_lines) == 1
    assert "[acg 訊息 #" in agy_lines[0]
    assert "acg plugin 已更新到 1.0.180" in agy_lines[0]
    assert "agents restart w1:p4" in agy_lines[0]


def test_reload_plugins_wait_times_out_and_exits_3(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fake.add("w1:p2", kind="claude", status="working", session="s2", real="s2")
    monkeypatch.setattr(agents_restart, "NOTIFY_WAIT_LIMIT", 10.0)

    assert run_agents(["reload-plugins", "--wait"]) == 3
    out = capsys.readouterr().out
    assert "w1:p2" in out
    assert "等候超過" in out
    assert fake.typed == []


def test_run_notify_detached_sends_when_ready_and_records_timeout_in_schedule(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p_ok = fake.add("w1:p2", kind="claude", status="working", session="s2", real="s2")
    p_slow = fake.add(
        "w1:p3", kind="codex", status="idle",
        real="01a25546-7777-7777-8777-0d01f4b07777", draft="still typing",
    )

    # 1. Becomes idle and empty -> delivers notice and frees schedule lock.
    pane_driver.claim_schedule("w1:p2")
    lock_ok = pane_driver._schedule_path("w1:p2")
    real_sleep = fake.clock.sleep
    ticks = 0

    def become_idle(seconds: float) -> None:
        nonlocal ticks
        real_sleep(seconds)
        ticks += 1
        if ticks == 2:
            p_ok.status = "idle"

    monkeypatch.setattr(agents_restart.time, "sleep", become_idle)
    assert cli_dispatch.main([agents_restart.NOTIFY_COMMAND, "w1:p2", "claude", "1.0.180", "60"], lambda: None) == 0
    assert not lock_ok.exists()
    assert fake.typed_lines("w1:p2") == ["/reload-plugins"]

    # 2. Stays with draft past limit -> records warning in autoupdate-last.json and frees lock.
    monkeypatch.setattr(agents_restart.time, "sleep", real_sleep)
    pane_driver.claim_schedule("w1:p3")
    lock_slow = pane_driver._schedule_path("w1:p3")
    assert cli_dispatch.main([agents_restart.NOTIFY_COMMAND, "w1:p3", "codex", "1.0.180", "10"], lambda: None) == 1
    assert not lock_slow.exists()
    assert fake.typed_lines(p_slow.id) == []
    last = autoupdate.last_run()
    assert last is not None
    steps = [s for s in last["steps"] if s.name == "重新載入 agent plugin"]
    assert len(steps) == 1 and steps[0].ok and steps[0].warn
    assert "w1:p3" in steps[0].note


def test_reload_plugins_without_proc_still_notifies_busy_codex_and_agy(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p_codex = fake.add("w1:p2", kind="codex", status="working", real="01a25546-8888-7888-8888-0d01f4b08888")
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind, **_kw: None)
    monkeypatch.setattr(
        claude_plugin, "installed_plugin_versions",
        lambda: {"claude": None, "codex": {"/h/.codex": "1.0.180"}, "agy": None},
    )

    real_sleep = fake.clock.sleep
    ticks = 0

    def finish(seconds: float) -> None:
        nonlocal ticks
        real_sleep(seconds)
        ticks += 1
        if ticks == 2:
            p_codex.status = "idle"

    monkeypatch.setattr(agents_restart.time, "sleep", finish)
    outcomes = agents_restart.reload_plugin_panes(wait=True, wait_limit=60.0)
    assert outcomes is not None
    assert outcomes[0].status == "notified"
    assert "agents restart w1:p2" in fake.typed_lines("w1:p2")[0]


def test_reload_plugins_respects_pane_lock(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p1", kind="claude", status="idle", session="s1", real="s1")
    monkeypatch.setattr(pane_driver, "LOCK_WAIT", 0.05)

    lock_name = f"pane-{pane_driver._digest(pane_driver._where(''), 'w1:p1')}.lock"
    with exclusive_lock(lock_name) as acquired:
        assert acquired
        outcome = agents_restart.reload_plugin_pane("w1:p1")

    assert outcome.status == "skipped"
    assert "另一個 acg" in outcome.detail
    assert fake.typed == []


def test_reload_plugins_dry_run_never_types(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p1", kind="claude", status="idle", session="s1", real="s1")
    fake.add("w1:p2", kind="codex", status="idle", real="01a25546-3333-7333-8333-0d01f4b0cccc")
    fake.add("w1:p3", kind="agy", status="idle", session="conv-3", real="conv-3")
    fake.add("w1:p9", kind="claude", status="idle", session="self-s", real="self-s")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")

    outcomes = agents_restart.reload_plugin_panes(dry_run=True)

    assert outcomes is not None
    by_pane = {o.pane: o for o in outcomes}
    assert by_pane["w1:p1"].status == "dry_run" and "/reload-plugins" in by_pane["w1:p1"].detail
    assert by_pane["w1:p2"].status == "dry_run"
    assert by_pane["w1:p3"].status == "dry_run"
    assert by_pane["w1:p9"].status == "skipped"
    assert fake.typed == []
    assert fake.keys == []


def test_reload_plugins_without_proc_reloads_claude_and_skips_codex_and_agy(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p1", kind="claude", status="idle", session="s-win", real="s-win")
    fake.add("w1:p2", kind="codex", status="idle", real="01a25546-4444-7444-8444-0d01f4b0dddd")
    fake.add("w1:p3", kind="agy", status="idle", session="conv-win", real="conv-win")
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind, **_kw: None)

    outcomes = agents_restart.reload_plugin_panes()

    assert outcomes is not None
    by_pane = {o.pane: o for o in outcomes}
    assert by_pane["w1:p1"].status == "reloaded"
    assert fake.typed_lines("w1:p1") == ["/reload-plugins"]
    # 跨平台行程資訊之後，沒有 /proc 時會說缺的是哪一樣(Codex 的帳號環境、agy 的 presence lock)
    assert by_pane["w1:p2"].status == "skipped"
    assert "CODEX_HOME" in by_pane["w1:p2"].detail or "/proc" in by_pane["w1:p2"].detail
    assert by_pane["w1:p2"].kind == "codex"
    assert by_pane["w1:p3"].status == "skipped"
    assert "presence lock" in by_pane["w1:p3"].detail or "/proc" in by_pane["w1:p3"].detail
    assert by_pane["w1:p3"].kind == "agy"
    assert fake.typed_lines("w1:p2") == []
    assert fake.typed_lines("w1:p3") == []


def test_cli_agents_reload_plugins_and_herdr_unavailable(
    fake: pane_fake.FakeHerdr, capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_agents(["reload-plugins", "--help"]) == 0
    assert "reload-plugins" in capsys.readouterr().out

    assert run_agents(["reload-plugins", "unexpected"]) == 1
    capsys.readouterr()

    fake.add("w1:p1", kind="claude", status="idle", session="s1", real="s1")
    assert run_agents(["reload-plugins", "--dry-run"]) == 0
    assert "/reload-plugins" in capsys.readouterr().out

    fake.down = True
    assert run_agents(["reload-plugins"]) == 2
    assert "herdr" in capsys.readouterr().out


def test_claude_plugin_ensure_reports_only_tools_whose_version_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(claude_plugin, "HOME", home)
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: "/fake/claude")
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.180")

    registry = home / ".claude" / "plugins" / "installed_plugins.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps({"plugins": {"acg@acg": [{"scope": "user", "version": "1.0.179"}]}}),
        encoding="utf-8",
    )

    def upgrade_claude(claude: str, *args: str) -> subprocess.CompletedProcess[str]:
        if args == ("list", "--json"):
            return subprocess.CompletedProcess(args, 0, json.dumps([{"id": "acg@acg", "scope": "user"}]), "")
        if args == ("marketplace", "list", "--json"):
            return subprocess.CompletedProcess(args, 0, json.dumps([{"name": "acg", "ref": "v1.0.180"}]), "")
        if args == ("update", "acg@acg"):
            registry.write_text(
                json.dumps({"plugins": {"acg@acg": [{"scope": "user", "version": "1.0.180"}]}}),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(args, 0, "updated", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(claude_plugin, "_run", upgrade_claude)
    assert claude_plugin.ensure("CSL426/ai-config") == {"claude"}

    # Second run: already at 1.0.180 -> no version change.
    assert claude_plugin.ensure("CSL426/ai-config") == set()


def test_update_auto_reloads_only_when_plugin_version_changed_and_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(update, "_run_update", lambda version=None: 0)
    monkeypatch.setattr(update, "_refresh_after_update", lambda: None)
    monkeypatch.setattr(update.sys, "frozen", False, raising=False)

    reloaded: list[set[str] | None] = []
    monkeypatch.setattr(
        agents_restart, "reload_plugin_panes",
        lambda *, dry_run=False, kinds=None, budget=agents_restart.RESTART_BUDGET: (
            reloaded.append(set(kinds) if kinds is not None else None) or []
        ),
    )

    # 1. Toggle OFF (default): plugin changed, must NOT reload.
    monkeypatch.setattr(claude_plugin, "ensure", lambda repo: {"claude"})
    assert update.run_update() == 0
    assert reloaded == []

    # 2. Toggle ON, plugin NOT changed: must NOT reload.
    autoupdate.set_reload_plugins(True)
    monkeypatch.setattr(claude_plugin, "ensure", lambda repo: set())
    assert update.run_update() == 0
    assert reloaded == []

    # 3. Toggle ON, plugin changed: reloads changed tools.
    monkeypatch.setattr(claude_plugin, "ensure", lambda repo: {"claude", "codex"})
    assert update.run_update() == 0
    assert reloaded == [{"claude", "codex"}]

    # 4. Frozen path (`__claude-plugin`): goes through the same reload trigger.
    reloaded.clear()
    assert cli_dispatch.main(["__claude-plugin"], lambda: None) == 0
    assert reloaded == [{"claude", "codex"}]

    # 5. Skip env set (during scheduled nightly): suppresses inline reload.
    reloaded.clear()
    monkeypatch.setenv("AI_CONFIG_SKIP_PLUGIN_RELOAD", "1")
    assert update.run_update() == 0
    assert reloaded == []
    monkeypatch.delenv("AI_CONFIG_SKIP_PLUGIN_RELOAD")

    # 6. herdr unreachable during update: update still succeeds.
    monkeypatch.setattr(
        agents_restart, "reload_plugin_panes",
        lambda *, dry_run=False, kinds=None, budget=agents_restart.RESTART_BUDGET: None,
    )
    assert update.run_update() == 0


def test_autoupdate_reload_plugins_cli_toggle_and_gui_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert autoupdate.reload_plugins_enabled() is False
    assert autoupdate.status()["reload_plugins"] is False

    assert run_autoupdate(["reload-plugins", "status"]) == 0
    assert "未啟用" in capsys.readouterr().out

    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    assert run_autoupdate(["reload-plugins", "enable"]) == 0
    out = capsys.readouterr().out
    assert autoupdate.reload_plugins_enabled() is True
    assert autoupdate.status()["reload_plugins"] is True
    assert "/proc" in out

    assert run_autoupdate(["reload-plugins", "disable"]) == 0
    assert autoupdate.reload_plugins_enabled() is False

    api = GuiApi()
    assert api.set_reload_plugins(True)["code"] == 0
    assert autoupdate.reload_plugins_enabled() is True
    assert api.set_reload_plugins(False)["code"] == 0
    assert autoupdate.reload_plugins_enabled() is False
    assert api.set_reload_plugins("yes")["error"] == "INVALID_ARGUMENT"


def test_nightly_triggers_reload_plugins_only_when_plugin_changed_and_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(autopush, "platform_name", lambda: "linux")
    monkeypatch.setattr(autopush, "_systemctl", Mock(return_value=Mock(returncode=0, stderr="")))
    monkeypatch.setattr(autopush, "forget_missed_runs", lambda timer: None)
    monkeypatch.setattr(autopush, "_claim_slot", lambda hour: None)
    monkeypatch.setattr(paths, "scheduled_command", lambda: ["acg"])

    autoupdate.enable()
    autoupdate.set_reload_plugins(True)

    # Case 1: plugin unchanged during autoupdate -> reload-plugins NOT invoked.
    snapshots = iter([
        {"claude": "1.0.180", "codex": {}, "agy": None},
        {"claude": "1.0.180", "codex": {}, "agy": None},
    ])
    monkeypatch.setattr(claude_plugin, "installed_plugin_versions", lambda: next(snapshots))
    monkeypatch.setattr(autoupdate, "run", lambda *, scheduled: 0)
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_subproc(argv, **kwargs):
        calls.append((list(argv), dict(kwargs.get("env") or {})))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(nightly.subprocess, "run", fake_subproc)
    assert nightly.run(12) == 0
    assert calls == []

    # Case 2: plugin version changed -> runs after restart-sessions with changed kinds and records step.
    autoupdate.set_restart_sessions(True)
    snapshots = iter([
        {"claude": "1.0.179", "codex": {"/h/.codex": "1.0.179"}, "agy": None},
        {"claude": "1.0.180", "codex": {"/h/.codex": "1.0.179"}, "agy": None},
    ])
    monkeypatch.setattr(claude_plugin, "installed_plugin_versions", lambda: next(snapshots))
    assert nightly.run(12) == 0
    assert [argv for argv, _ in calls] == [
        ["acg", "agents", "restart", "--stale"],
        ["acg", "agents", "reload-plugins", "--wait"],
    ]
    assert calls[1][1].get("AI_CONFIG_RELOAD_PLUGIN_KINDS") == "claude"
    last = autoupdate.last_run()
    assert last is not None
    reload_steps = [s for s in last["steps"] if s.name == "重新載入 agent plugin"]
    assert len(reload_steps) == 1 and reload_steps[0].ok and not reload_steps[0].warn

    # Case 3: herdr unreachable (exit 2) -> warning step, nightly still returns 0.
    autoupdate.set_restart_sessions(False)
    snapshots = iter([
        {"claude": "1.0.179", "codex": {}, "agy": None},
        {"claude": "1.0.180", "codex": {}, "agy": None},
    ])
    monkeypatch.setattr(claude_plugin, "installed_plugin_versions", lambda: next(snapshots))
    monkeypatch.setattr(
        nightly.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 2, "", ""),
    )
    assert nightly.run(12) == 0
    last = autoupdate.last_run()
    assert last is not None
    reload_steps = [s for s in last["steps"] if s.name == "重新載入 agent plugin"]
    assert len(reload_steps) == 1 and reload_steps[0].ok and reload_steps[0].warn

    # Case 4: deferred notify wait timed out (exit 3) -> warning step records timed-out pane, nightly returns 0.
    snapshots = iter([
        {"claude": "1.0.179", "codex": {}, "agy": None},
        {"claude": "1.0.180", "codex": {}, "agy": None},
    ])
    monkeypatch.setattr(claude_plugin, "installed_plugin_versions", lambda: next(snapshots))
    monkeypatch.setattr(
        nightly.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 3, "⚠ 略過 w1:p2 (claude): 等候超過 30 分鐘仍未閒置或輸入框仍有草稿，未送出通知\n", "",
        ),
    )
    assert nightly.run(12) == 0
    last = autoupdate.last_run()
    assert last is not None
    reload_steps = [s for s in last["steps"] if s.name == "重新載入 agent plugin"]
    assert len(reload_steps) == 1 and reload_steps[0].ok and reload_steps[0].warn
    assert "w1:p2" in reload_steps[0].note

    # Case 5: reload fails (exit 1) -> failure step, nightly returns 1.
    snapshots = iter([
        {"claude": "1.0.179", "codex": {}, "agy": None},
        {"claude": "1.0.180", "codex": {}, "agy": None},
    ])
    monkeypatch.setattr(claude_plugin, "installed_plugin_versions", lambda: next(snapshots))
    monkeypatch.setattr(
        nightly.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, "", ""),
    )
    assert nightly.run(12) == 1
    last = autoupdate.last_run()
    assert last is not None
    reload_steps = [s for s in last["steps"] if s.name == "重新載入 agent plugin"]
    assert len(reload_steps) == 1 and not reload_steps[0].ok


def test_scheduled_autoupdate_suppresses_inline_plugin_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_env: list[str | None] = []

    def fake_update_acg():
        import os

        seen_env.append(os.environ.get("AI_CONFIG_SKIP_PLUGIN_RELOAD"))
        return autoupdate.Step("acg", before="1.0.179", after="1.0.180")

    monkeypatch.setattr(autoupdate, "_update_tool", lambda tool: None)
    monkeypatch.setattr(autoupdate, "_update_herdr", lambda: None)
    monkeypatch.setattr(autoupdate, "_update_acg", fake_update_acg)
    monkeypatch.setattr(autoupdate, "tidy_enabled", lambda: False)

    assert autoupdate.run(scheduled=True) == 0
    assert autoupdate.run(scheduled=False) == 0
    assert seen_env == ["1", None]


def test_cli_reload_plugins_honors_kinds_env(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p1", kind="claude", status="idle", session="s1", real="s1")
    fake.add("w1:p2", kind="codex", status="idle", real="01a25546-5555-7555-8555-0d01f4b0eeee")
    monkeypatch.setenv("AI_CONFIG_RELOAD_PLUGIN_KINDS", "claude")

    assert run_agents(["reload-plugins"]) == 0
    assert fake.typed_lines("w1:p1") == ["/reload-plugins"]
    assert fake.typed_lines("w1:p2") == []


def test_completion_and_surfaces_document_reload_plugins(capsys: pytest.CaptureFixture[str]) -> None:
    from ai_config.__main__ import usage

    usage()
    help_text = capsys.readouterr().out
    assert "reload-plugins" in help_text

    bash_script = render_completion("bash")
    ps_script = render_completion("powershell")
    assert "reload-plugins" in bash_script
    assert "reload-plugins" in ps_script

    guide_text = render_guide()
    assert "agents reload-plugins" in guide_text
    assert "autoupdate reload-plugins" in guide_text

    agents_skill = (REPO_ROOT / "plugin/skills/agents/SKILL.md").read_text(encoding="utf-8")
    assert "reload-plugins" in agents_skill
    assert "/reload-plugins" in agents_skill

    autoupdate_skill = (REPO_ROOT / "plugin/skills/autoupdate/SKILL.md").read_text(encoding="utf-8")
    assert "reload-plugins" in autoupdate_skill


def test_a_deferred_claude_reload_reports_why_it_did_not_send(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 1.0.180: every skip was retried and the timeout claimed the pane was still busy."""
    fake.add("w1:p2", kind="claude", status="working", session="s2", real="s2")
    real_sleep = fake.clock.sleep
    ticks = 0

    def idle_without_a_process(seconds: float) -> None:
        nonlocal ticks
        real_sleep(seconds)
        ticks += 1
        if ticks == 2:
            fake.panes["w1:p2"].status = "idle"
            monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind, **_kw: None)

    monkeypatch.setattr(agents_restart.time, "sleep", idle_without_a_process)

    outcomes = agents_restart._wait_and_notify_panes(
        [("w1:p2", pane_agents.CLAUDE, "1.0.180")], wait_limit=600.0,
    )

    assert outcomes[0].status == "skipped"
    assert "行程" in outcomes[0].detail
    assert fake.typed_lines("w1:p2") == []


def test_scheduling_a_claude_reload_says_it_will_reload_not_notify(
    fake: pane_fake.FakeHerdr,
) -> None:
    fake.add("w1:p2", kind="claude", status="working", session="s2", real="s2")

    outcome = agents_restart.reload_plugin_pane("w1:p2", dry_run=True)

    assert "/reload-plugins" in outcome.detail and "通知" not in outcome.detail
