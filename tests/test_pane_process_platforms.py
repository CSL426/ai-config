"""Cross-platform pane process lookup and operations at the herdr boundary."""

import ctypes
import subprocess
from ctypes import wintypes
from types import SimpleNamespace
from unittest.mock import Mock

import pane_fake
import pytest

from ai_config import agents_restart, handoff_restart, pane_agents, processes

SESSION = "019a0000-0000-7000-8000-000000000001"
PANE = "w1:p1"


@pytest.fixture
def fake(monkeypatch, tmp_path):
    native_pid = pane_agents.pane_pid
    driver = pane_fake.install(monkeypatch)
    monkeypatch.setattr(pane_agents, "pane_pid", native_pid)
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(agents_restart.rc_autostart, "enabled", lambda: False)
    monkeypatch.setattr(agents_restart, "failures_path", lambda: tmp_path / "failures.json")
    return driver


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_herdr_pid_and_native_exe_drive_staleness(fake, monkeypatch, platform):
    monkeypatch.setattr(processes, "sys", SimpleNamespace(platform=platform), raising=False)
    pane = fake.add(PANE, kind="agy")
    argv = subprocess.run
    if platform == "darwin":
        exe = "/Library/Application Support/Antigravity/agy.123.old"

        def run(command, *args, **kwargs):
            if command[0] == "/bin/ps":
                assert command == ["/bin/ps", "-o", "comm=", "-p", str(pane.pid)]
                return subprocess.CompletedProcess(command, 0, f"{exe}\n", "")
            return argv(command, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", run)
    else:
        exe = r"C:\Program Files\Antigravity\agy.123.old"
        original = fake.handle

        def handle(args):
            if args[:2] == ["pane", "process-info"]:
                code, out, err = original(args)
                return code, out.replace('"name": "agy"', '"name": "AGY.EXE"'), err
            return original(args)

        monkeypatch.setattr(fake, "handle", handle)

        def query(handle, flags, image, length):
            assert (handle, flags) == (123, 0)
            image.value = exe
            ctypes.cast(length, ctypes.POINTER(wintypes.DWORD)).contents.value = len(exe)
            return True

        kernel = SimpleNamespace(
            OpenProcess=Mock(return_value=123), CloseHandle=Mock(),
            QueryFullProcessImageNameW=Mock(side_effect=query),
        )
        monkeypatch.setattr(processes, "_kernel32", lambda: kernel)

    assert pane_agents.pane_pid(PANE, pane_agents.AGY) == pane.pid
    assert pane_agents.running_exe(pane.pid) == exe
    assert pane_agents.pane_stale(pane_agents.AGY, pane.pid, installed="") is True
    if platform == "win32":
        kernel.OpenProcess.assert_called_with(0x1000, False, pane.pid)
        kernel.CloseHandle.assert_called_with(123)


def test_native_pane_process_rejects_ambiguous_or_noninteractive_candidates(monkeypatch):
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    from ai_config import pane_driver

    rows = [
        {"name": "codex.exe", "pid": 100, "argv": ["codex.exe", "app-server"]},
        {"name": "codex.exe", "pid": 101, "argv": ["codex.exe", "resume", SESSION]},
        {"name": "codex.exe", "pid": True},
    ]
    monkeypatch.setattr(pane_driver, "process_info", lambda pane: {"foreground_processes": rows})
    assert pane_agents.pane_pid(PANE, pane_agents.CODEX) == 101
    rows.append({"name": "codex.exe", "pid": 102, "argv": ["codex.exe"]})
    assert pane_agents.pane_pid(PANE, pane_agents.CODEX) is None


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_native_claude_restarts_using_its_session_record(fake, monkeypatch, platform):
    monkeypatch.setattr(processes, "sys", SimpleNamespace(platform=platform), raising=False)
    if platform == "win32":
        monkeypatch.setattr(processes, "_windows_process_parents", lambda: {50: 20}, raising=False)
    pane = fake.add(PANE, kind="claude", real=SESSION, session=SESSION)
    old_pid = pane.pid

    outcome = agents_restart.restart_pane(PANE)

    assert outcome.status == "restarted", outcome.detail
    assert pane.pid != old_pid
    assert fake.typed_lines() == ["/exit", f"claude -r {SESSION}"]


def test_native_restart_checks_session_record_and_codex_environment_before_exit(fake, monkeypatch):
    fake.add(PANE, kind="claude", real=SESSION, session=SESSION)
    fake.add("w1:p2", kind="codex", real=SESSION)
    monkeypatch.setattr(pane_agents, "claude_session_record", lambda pid: {})

    claude = agents_restart.restart_pane(PANE)
    codex = agents_restart.restart_pane("w1:p2")

    assert claude.status == "skipped" and "session" in claude.detail
    assert codex.status == "skipped" and "CODEX_HOME" in codex.detail
    assert fake.typed_lines() == []


def test_native_agy_handoff_refuses_before_scheduling_when_no_conversation_can_be_read(fake, monkeypatch):
    monkeypatch.setenv("HERDR_PANE_ID", PANE)
    fake.add(PANE, kind="agy", session="conv", real="conv")
    monkeypatch.setattr(pane_agents, "agy_presence_session", lambda pid, **_kw: "")
    spawn = Mock()
    monkeypatch.setattr(handoff_restart.pane_driver, "spawn_detached", spawn)
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda *a: None)
    with pytest.raises(handoff_restart.RestartError, match="presence"):
        handoff_restart.schedule("thread")

    spawn.assert_not_called()
    assert fake.typed_lines() == []


def test_native_agy_handoff_schedules_when_the_os_names_its_conversation(fake, monkeypatch):
    monkeypatch.setenv("HERDR_PANE_ID", PANE)
    fake.add(PANE, kind="agy", session="conv", real="conv")
    monkeypatch.setattr(pane_agents, "agy_presence_session", lambda pid, **_kw: "conv")
    spawn = Mock(return_value=PANE)
    monkeypatch.setattr(handoff_restart.pane_driver, "spawn_detached", spawn)
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda *a: None)

    handoff_restart.schedule("thread")

    spawn.assert_called_once()
    assert spawn.call_args.args[0][2] == "conv"


def test_windows_claude_old_exe_and_version_named_process_match(monkeypatch):
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(processes, "sys", SimpleNamespace(platform="win32"), raising=False)
    exe = r"C:\Users\u\.local\share\claude\versions\2.1.339.EXE"
    monkeypatch.setattr(processes, "executable_path", lambda pid: exe if pid == 444 else "")
    from ai_config import pane_driver

    rows = [{"name": "2.1.339.EXE", "pid": 444}]
    monkeypatch.setattr(pane_driver, "process_info", lambda pane: {"foreground_processes": rows})

    assert pane_agents.pane_pid(PANE, pane_agents.CLAUDE) == 444
    assert pane_agents.parse_exe_version(exe, pane_agents.CLAUDE) == "2.1.339"
    assert pane_agents.stale(running_exe=r"C:\Users\u\.local\bin\claude.exe.old.170000") is True


def test_shell_has_no_windows_children_checks_snapshot(monkeypatch):
    monkeypatch.setattr(processes, "sys", SimpleNamespace(platform="win32"), raising=False)
    monkeypatch.setattr(processes, "executable_path", lambda pid: "")
    monkeypatch.setattr(processes, "_windows_process_parents", lambda: {50: 20})
    assert processes.shell_has_no_windows_children(50) is True

    monkeypatch.setattr(processes, "_windows_process_parents", lambda: {50: 20, 60: 50})
    assert processes.shell_has_no_windows_children(50) is False

    monkeypatch.setattr(processes, "_windows_process_parents", lambda: {60: 20})
    assert processes.shell_has_no_windows_children(50) is False

    monkeypatch.setattr(processes, "_windows_process_parents", lambda: None)
    assert processes.shell_has_no_windows_children(50) is False


def test_shell_has_no_windows_children_accepts_git_bash_launcher_shape(monkeypatch):
    # Windows 實測 2026-12-21:herdr 的 shell_pid 是 Git\bin\bash.exe 啟動器,底下永遠有一個
    # usr\bin\bash.exe 才是真的 shell;agy 退出後這個形狀不該被當成還有程式在跑
    paths = {
        50: r"C:\Program Files\Git\bin\bash.exe",
        60: r"C:\Program Files\Git\usr\bin\bash.exe",
        70: r"C:\Program Files\Git\usr\bin\agy.exe",
    }
    monkeypatch.setattr(processes, "sys", SimpleNamespace(platform="win32"), raising=False)
    monkeypatch.setattr(processes, "executable_path", lambda pid: paths.get(pid, ""))

    monkeypatch.setattr(processes, "_windows_process_parents", lambda: {50: 20, 60: 50})
    assert processes.shell_has_no_windows_children(50) is True

    # 真 shell 底下還有程式(agy 還在跑)
    monkeypatch.setattr(processes, "_windows_process_parents", lambda: {50: 20, 60: 50, 80: 60})
    assert processes.shell_has_no_windows_children(50) is False

    # 唯一的子行程不是同一份 Git 的 usr\bin\bash.exe
    monkeypatch.setattr(processes, "_windows_process_parents", lambda: {50: 20, 70: 50})
    assert processes.shell_has_no_windows_children(50) is False

    # 啟動器底下除了 shell 還有別的程式
    monkeypatch.setattr(processes, "_windows_process_parents", lambda: {50: 20, 60: 50, 70: 50})
    assert processes.shell_has_no_windows_children(50) is False

    # 讀不到路徑就不猜
    monkeypatch.setattr(processes, "executable_path", lambda pid: "")
    monkeypatch.setattr(processes, "_windows_process_parents", lambda: {50: 20, 60: 50})
    assert processes.shell_has_no_windows_children(50) is False


def test_native_switch_account_refuses_without_codex_env_even_when_herdr_gives_pid(
    fake, tmp_path, monkeypatch,
):
    from ai_config import agent_helpers as helpers
    from ai_config import keepalive_runner

    h1 = tmp_path / ".codex-a"
    h2 = tmp_path / ".codex-b"
    for h in (h1, h2):
        h.mkdir()
        (h / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(keepalive_runner, "codex_homes", lambda: [h1, h2])
    fake.add(PANE, kind="codex", real=SESSION)

    with pytest.raises(helpers.HelperError, match="CODEX_HOME"):
        helpers.switch_account(PANE)
    assert fake.typed_lines() == []


def test_close_accepts_restored_terminal_when_only_agent_get_has_managed_name(
    fake, tmp_path, monkeypatch,
):
    import hashlib
    import json

    from ai_config import agent_helpers as helpers
    from ai_config import autoupdate

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(autoupdate, "state_dir", lambda: tmp_path / "state" / "acg")
    old_terminal = "term_orig"
    managed_name = "helper-" + hashlib.sha256(old_terminal.encode()).hexdigest()[:16]
    # Real herdr `pane get` omits `name`; only `agent get` includes `name`.
    fake.add(PANE, kind="claude", terminal="term_restored", name=managed_name)
    state_file = helpers._state_path(PANE)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"terminal_id": old_terminal, "name": "小幫手"}) + "\n", encoding="utf-8")

    assert helpers.close(PANE) == f"已關閉 {PANE}"
    assert PANE not in fake.panes
    assert not state_file.exists()


@pytest.mark.parametrize(
    "kind, helper",
    [
        (pane_agents.CLAUDE, ["claude", "-cp", "hi"]),
        (pane_agents.CLAUDE, ["claude", "--print=json", "hi"]),
        (pane_agents.CLAUDE, ["node", "/x/@anthropic-ai/claude-code/cli.js", "-p", "hi"]),
        (pane_agents.CODEX, ["codex.exe", "exec", "hi"]),
        (pane_agents.CODEX, ["node", "/x/bin/codex.js", "exec", "hi"]),
    ],
)
def test_native_pane_process_skips_one_shot_runs(monkeypatch, kind, helper):
    """Review 1.0.180: `claude -cp` and `codex exec` were taken for the pane's interactive agent."""
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    from ai_config import pane_driver

    rows = [
        {"name": helper[0], "pid": 200, "argv": helper},
        {"name": helper[0], "pid": 201, "argv": [helper[0], *helper[1:2]][:1]},
    ]
    if helper[0] == "node":
        rows[1]["argv"] = helper[:2]
    monkeypatch.setattr(pane_driver, "process_info", lambda pane: {"foreground_processes": rows})

    assert pane_agents.pane_pid(PANE, kind) == 201


def test_git_bash_normalized_paths_and_reused_pid(monkeypatch):
    launcher = r"C:\Program Files\Git\bin\bash.exe"
    child = r"C:\Program Files\Git\bin\..\usr\bin\bash.exe"
    assert processes._is_git_bash_shell(launcher, child)
    monkeypatch.setattr(processes.sys, "platform", "win32")
    parents = {50: 1, 51: 50, 52: 50, 53: 51}
    times = {50: 100, 51: 101, 52: 99, 53: 100}
    monkeypatch.setattr(processes, "_windows_process_parents", lambda: parents)
    monkeypatch.setattr(processes, "_windows_started", times.get)
    monkeypatch.setattr(processes, "executable_path", {50: launcher, 51: child}.get)
    assert processes.shell_has_no_windows_children(50)
    times.pop(53)
    assert not processes.shell_has_no_windows_children(50)
    parents.pop(53)
    times[52] = 100
    assert not processes.shell_has_no_windows_children(50)
