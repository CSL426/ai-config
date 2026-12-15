import json
import os
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_config import codex_archive as archive
from ai_config import console, messaging
from ai_config.__main__ import main

_panes = archive._panes

ORIGINAL = "019bb8db-4d20-78ec-b186-898035edd755"


def write_rollout(home, thread, cwd, parent=None):
    path = home / "sessions" / "2026" / "01" / "01" / f"rollout-2026-01-01T12-00-00-{thread}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"id": thread, "cwd": str(cwd)}
    if parent:
        payload["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}
    path.write_text(json.dumps({"type": "session_meta", "payload": payload}) + "\n")
    return path


@pytest.fixture
def fake_codex(monkeypatch, tmp_path):
    user = tmp_path / "user"
    user.mkdir()
    temporary = tmp_path / "temp"
    temporary.mkdir()
    monkeypatch.setattr(archive.paths, "HOME", user)
    monkeypatch.setattr(archive, "_temp_roots", lambda: {temporary})
    monkeypatch.setattr(archive, "_panes", list)
    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr(archive.pane_agents, "PROC_ROOT", proc)
    monkeypatch.setattr(archive.pane_agents, "_is_proc_available", lambda root: root.is_dir())
    binary = tmp_path / "bin" / "codex.cmd"
    monkeypatch.setattr(archive, "codex_binary", lambda: str(binary))
    monkeypatch.setattr(archive.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    monkeypatch.setenv("CODEX_EXEC_SERVER_URL", "test-only")
    calls = []

    def run(argv, *, env, cwd, creationflags, **_):
        assert argv[:3] == [str(binary), "--no-daemon", "archive"]
        assert creationflags == 0x08000000
        assert cwd.is_relative_to(tmp_path)
        assert env["CODEX_HOME"] == str(cwd)
        assert "CODEX_EXEC_SERVER_URL" not in env
        calls.append((cwd, argv[-1], env.get("CODEX_SQLITE_HOME")))
        file, = (cwd / "sessions").rglob(f"*{argv[-1]}.jsonl")
        destination = cwd / "archived_sessions" / file.name
        destination.parent.mkdir(exist_ok=True)
        file.rename(destination)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(archive.subprocess, "run", run)
    return user, temporary, calls


def thread(number):
    return f"019bb8db-4d20-78ec-b186-{number:012d}"


def test_tidy_preview_filters_all_homes_and_preserves_database_env(fake_codex, monkeypatch, capsys):
    user, temporary, calls = fake_codex
    first = user / ".codex"
    other = user / ".codex-other"
    stub_sqlite = str(user / "state")
    monkeypatch.setenv("CODEX_HOME", str(first))
    monkeypatch.setenv("CODEX_SQLITE_HOME", stub_sqlite)
    write_rollout(first, thread(1), temporary / "copy")
    write_rollout(other, thread(1), temporary / "copy")
    write_rollout(other, thread(2), user / ".worktree" / "removed" / "nested")
    write_rollout(first, thread(3), temporary / "active")
    write_rollout(first, thread(4), temporary / "active-without-id")
    write_rollout(first, thread(5), temporary.with_name("temp-extra"))
    write_rollout(first, thread(6), user / ".worktree" / "current" / "gone-subdir")
    (user / ".worktree" / "current").mkdir(parents=True)
    invalid = write_rollout(first, thread(7), temporary)
    invalid.write_text('{"type": "session_meta", "payload": {}}\n')
    write_rollout(first, thread(8), temporary / "duplicate")
    write_rollout(other, thread(8), user / "keep")
    monkeypatch.setattr(archive, "_panes", lambda: [
        {"agent": "codex", "agent_session": {"value": thread(3)}, "cwd": str(user)},
        {"agent": "codex", "foreground_cwd": str(temporary / "active-without-id")},
    ])
    monkeypatch.setattr(console, "_FORCE", False)
    assert main(["agents", "tidy"]) == 0
    assert calls == []
    output = capsys.readouterr().out
    assert output.count(thread(1)) == 1
    assert thread(2) in output
    assert all(thread(number) not in output for number in range(3, 9))
    assert main(["agents", "tidy", "--yes", "--dry-run"]) == 0
    assert calls == []
    assert main(["agents", "tidy", "--yes"]) == 0
    assert calls == [(first, thread(1), stub_sqlite), (other, thread(2), None)]


def test_tidy_rechecks_live_threads_before_archiving(fake_codex, monkeypatch):
    user, temporary, calls = fake_codex
    write_rollout(user / ".codex", ORIGINAL, temporary)
    proc_root = archive.pane_agents.PROC_ROOT

    def active():
        _make_proc(proc_root, 42, "codex", ["codex", "resume", ORIGINAL])
        return set(), set()

    monkeypatch.setattr(archive, "active", active)

    assert archive.tidy(dry_run=False) == 0
    assert calls == []


def test_pane_rollout_requires_first_header_with_matching_id_and_cwd(fake_codex, monkeypatch):
    user, temporary, _ = fake_codex
    home = user / ".codex"
    env = {"HOME": str(user), "CODEX_HOME": str(home), "CODEX_SQLITE_HOME": str(user / "db")}
    path = write_rollout(home, ORIGINAL, temporary)
    monkeypatch.setattr(archive.pane_agents, "process_environ", lambda *a, **kw: env)
    monkeypatch.setattr(archive, "_open_rollouts", lambda _: set())

    assert archive.pane_rollout(123, user, ORIGINAL) is None
    assert archive.pane_rollout(123, str(temporary), thread(1)) is None
    actual = archive.pane_rollout(123, str(temporary), ORIGINAL)
    assert actual == (
        archive.Rollout(home, path, ORIGINAL, temporary), {"CODEX_SQLITE_HOME": env["CODEX_SQLITE_HOME"]},
    )

    write_rollout(home, thread(1), temporary)
    assert archive.pane_rollout(123, str(temporary), ORIGINAL) is None
    monkeypatch.setattr(archive, "_open_rollouts", lambda _: {path})
    assert archive.pane_rollout(123, str(temporary), thread(1)) == actual
    path.write_text('{"type":"event_msg"}\n' + path.read_text())
    assert archive.pane_rollout(123, str(temporary), ORIGINAL) is None


def test_active_uses_every_running_herdr_session(fake_codex, monkeypatch):
    calls = []
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    monkeypatch.setattr(archive.shutil, "which", lambda _: "herdr")
    monkeypatch.setattr(archive, "_panes", _panes)

    def query(*args, socket_path=""):
        calls.append((args, socket_path))
        if args[0] == "session":
            return {"sessions": [
                {"running": True, "socket_path": "first"},
                {"running": True, "socket_path": "second"},
                {"running": False, "socket_path": "offline"},
            ]}
        return {"result": {"panes": [
            {"agent": "codex", "agent_session": thread(1 if socket_path == "first" else 2), "cwd": os.getcwd()},
        ]}}

    monkeypatch.setattr(messaging, "_herdr", query)
    ids, cwds = archive.active()
    assert ids == {thread(1), thread(2)}
    assert cwds == {Path.cwd().resolve()}
    assert [socket for _, socket in calls] == ["", "first", "second"]


def test_archive_refuses_existing_archive_and_duplicate_name(fake_codex):
    user, temporary, calls = fake_codex
    home = user / ".codex"
    path = write_rollout(home, ORIGINAL, temporary)
    row = archive.Rollout(home, path, ORIGINAL, temporary)
    archived = home / "archived_sessions" / path.name
    archived.parent.mkdir()
    archived.write_text("existing bytes")
    with pytest.raises(RuntimeError, match="同名"):
        archive.archive(row, {})
    assert archived.read_text() == "existing bytes"
    archived.unlink()
    duplicate = path.parent / path.name.replace("12-00", "13-00")
    duplicate.write_bytes(path.read_bytes())
    with pytest.raises(RuntimeError, match="同 ID"):
        archive.archive(row, {})
    assert calls == []


def test_tidy_protects_parents_of_active_or_permanent_spawned_threads(fake_codex, monkeypatch, capsys):
    user, temporary, calls = fake_codex
    home = user / ".codex"
    write_rollout(home, thread(1), temporary)
    write_rollout(home, thread(2), user / "active", parent=thread(1))
    write_rollout(home, thread(3), temporary)
    write_rollout(home, thread(4), user / "permanent", parent=thread(3))
    monkeypatch.setattr(archive, "_panes", lambda: [
        {"agent": "codex", "cwd": str(user / "active")},
    ])

    assert archive.tidy(dry_run=False) == 0
    assert "沒有符合條件" in capsys.readouterr().out
    assert calls == []


def test_home_discovery_limits_names_even_with_process_overrides(fake_codex, monkeypatch):
    user, temporary, _ = fake_codex
    default = user / ".codex"
    account = user / ".codex-work"
    backup = user / ".codex.bak"
    empty_suffix = user / ".codex-"
    foreign = user.parent / "foreign"
    for home in (default, account, backup, empty_suffix, foreign):
        write_rollout(home, ORIGINAL, temporary)
    sqlite = str(user / "db")
    monkeypatch.setenv("CODEX_HOME", str(backup))
    environments = {
        1: {"HOME": str(user), "CODEX_HOME": str(account), "CODEX_SQLITE_HOME": sqlite},
        2: {"HOME": str(foreign), "CODEX_HOME": str(account), "CODEX_SQLITE_HOME": "/foreign"},
        3: {"HOME": str(user), "CODEX_HOME": str(backup)},
        4: {"HOME": str(user), "CODEX_HOME": str(foreign)},
    }
    monkeypatch.setattr(archive, "_processes", lambda: [Path(str(pid)) for pid in environments])
    monkeypatch.setattr(archive.pane_agents, "process_environ", lambda pid, **_: environments[pid])

    assert archive._homes() == {default: set(), account: {sqlite}}


def test_tidy_age_uses_latest_rollout_write_and_strict_boundary(fake_codex, monkeypatch, capsys):
    user, temporary, calls = fake_codex
    home = user / ".codex"
    other = user / ".codex-other"
    now = 1_800_000_000 * 10**9
    cutoff = now - 24 * 3600 * 10**9
    monkeypatch.setattr(archive.time, "time_ns", lambda: now)
    monkeypatch.setattr(console, "_FORCE", False)
    for number, stamp in [(1, cutoff - 10**9), (2, cutoff), (3, now), (4, cutoff - 10**9), (5, now),
                          (6, cutoff - 10**9)]:
        path = write_rollout(home, thread(number), temporary, parent=thread(4) if number == 5 else None)
        os.utime(path, ns=(stamp, stamp))
    copy = write_rollout(other, thread(6), temporary)
    os.utime(copy, ns=(now, now))

    assert main(["agents", "tidy", "--yes", "--older-than-hours", "0"]) == 1
    assert not calls
    assert main(["agents", "tidy", "--yes", "--older-than-hours", "24", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"archived": 1, "failed": 0}
    assert calls == [(home, thread(1), None)]


def test_tidy_rechecks_age_after_inventory(fake_codex, monkeypatch):
    user, temporary, calls = fake_codex
    now = 1_800_000_000 * 10**9
    old = now - 25 * 3600 * 10**9
    path = write_rollout(user / ".codex", ORIGINAL, temporary)
    os.utime(path, ns=(old, old))
    monkeypatch.setattr(archive.time, "time_ns", lambda: now)
    checks = 0
    disposable = archive._disposable

    def eligible(cwd):
        nonlocal checks
        checks += 1
        if checks == 2:
            os.utime(path, ns=(now, now))
        return disposable(cwd)

    monkeypatch.setattr(archive, "_disposable", eligible)
    assert archive.tidy(dry_run=False, older_than_hours=24) == 0
    assert checks == 2
    assert calls == []


def _make_proc(root, pid, comm, cmdline):
    proc = root / str(pid)
    (proc / "fd").mkdir(parents=True)
    (proc / "comm").write_text(comm, encoding="utf-8")
    (proc / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in cmdline) + b"\0")
    return proc


@pytest.mark.skipif(os.name == "nt", reason="Linux /proc symlinks")
def test_tidy_protects_app_server_fd_and_non_herdr_cwd(fake_codex):
    user, temporary, calls = fake_codex
    home = user / ".codex"
    live_by_fd = write_rollout(home, thread(1), temporary / "daemon-workdir")
    live_by_cwd = write_rollout(home, thread(2), temporary / "non-herdr")
    write_rollout(home, thread(3), temporary / "inactive")
    proc_root = archive.pane_agents.PROC_ROOT
    server = _make_proc(proc_root, 81, "codex", ["codex", "app-server"])
    tui = _make_proc(proc_root, 82, "node", ["node", "/opt/bin/codex.mjs"])
    (server / "fd" / "1").symlink_to(live_by_fd)
    (server / "cwd").symlink_to(user)
    (tui / "cwd").symlink_to(temporary / "non-herdr", target_is_directory=True)
    assert not archive.pane_agents._matches_proc_kind(server, archive.pane_agents.CODEX)[0]

    assert archive.tidy(dry_run=False) == 0
    assert live_by_fd.exists() and live_by_cwd.exists()
    assert calls == [(home, thread(3), None)]


@pytest.mark.parametrize(
    "failure", ["path", "running-without-path", "session", "pane", "proc", "connection", "socket"],
)
def test_tidy_fails_closed_when_activity_is_unknown(fake_codex, monkeypatch, failure):
    user, temporary, calls = fake_codex
    path = write_rollout(user / ".codex", ORIGINAL, temporary)
    monkeypatch.setattr(archive, "_panes", _panes)
    for name in ("HERDR_SOCKET_PATH", "HERDR_SESSION", "HERDR_PANE_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(archive.shutil, "which", lambda _: None if failure.endswith("path") else "herdr")
    monkeypatch.setattr(archive, "_herdr_binary", lambda: "known/herdr" if failure == "path" else None)
    if failure == "running-without-path":
        _make_proc(archive.pane_agents.PROC_ROOT, 84, "herdr", ["herdr", "server"])
    if failure == "proc":
        monkeypatch.setattr(archive.pane_agents, "PROC_ROOT", user / "no-proc")
        monkeypatch.setattr(archive.paths, "NATIVE_WINDOWS", True)
    socket_path = user / "stub-socket"
    if failure == "socket":
        socket_path.touch()
    sessions = [{"running": failure == "pane", "socket_path": str(socket_path)}]
    if failure == "connection":
        sessions[0]["connection_error"] = "permission denied"
    monkeypatch.setattr(messaging, "_herdr", lambda *args, **_: (
        {"sessions": sessions} if failure in {"pane", "connection", "socket"} and args[0] == "session" else None
    ))

    with pytest.raises(RuntimeError, match="無法確認"):
        archive.tidy(dry_run=False)
    assert path.exists()
    assert not calls


def test_tidy_checks_herdr_once_and_rechecks_only_the_candidate_family(fake_codex, monkeypatch):
    user, temporary, calls = fake_codex
    home = user / ".codex"
    for number in range(1, 6):
        write_rollout(home, thread(number), temporary / str(number), parent=thread(1) if number == 2 else None)
    checks = []
    listings = []
    disposable = archive._disposable

    def eligible(cwd):
        checks.append(cwd.name)
        return disposable(cwd)

    def panes():
        listings.append(True)
        return []

    monkeypatch.setattr(archive, "_panes", panes)
    monkeypatch.setattr(archive, "_disposable", eligible)

    assert archive.tidy(dry_run=False) == 0
    assert len(listings) == 1
    assert len(calls) == 5
    assert sorted(checks) == ["1", "1", "2", "2", "2", "3", "3", "4", "4", "5", "5"]


def test_temp_roots_use_only_platform_temp_and_reject_home_ancestors(tmp_path, monkeypatch):
    home = tmp_path / "actual-home"
    monkeypatch.setattr(archive.paths, "HOME", home)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(home))
    monkeypatch.setattr(archive.paths, "NATIVE_WINDOWS", False)
    fixed = Path("/tmp").resolve()
    assert archive._temp_roots() == (set() if home.resolve().is_relative_to(fixed) else {fixed})
    monkeypatch.setattr(archive.paths, "NATIVE_WINDOWS", True)
    for path in (home, home.parent):
        monkeypatch.setenv("TEMP", str(path))
        assert archive._temp_roots() == set()
        assert not archive._disposable(home / "permanent-project")
    tmp = home / "dedicated-temp"
    monkeypatch.setenv("TEMP", str(tmp))
    assert archive._temp_roots() == {tmp.resolve()}
    assert archive._disposable(tmp / "experiment")


@pytest.mark.parametrize("state", ["Z", "X", "x", "race", "S", "threads", "stat", "task"])
def test_tidy_denied_fd_only_skips_finished_processes(fake_codex, monkeypatch, state):
    user, temporary, calls = fake_codex
    home = user / ".codex"
    path = write_rollout(home, ORIGINAL, temporary)
    proc = _make_proc(archive.pane_agents.PROC_ROOT, 81, "codex", ["codex"])
    (proc / "task" / "81").mkdir(parents=True)
    if state == "threads":
        (proc / "task" / "82").mkdir()
    status = "S" if state == "race" else state if len(state) == 1 else "Z"
    (proc / "stat").write_text(f"81 (co)dex) {status} 1", encoding="utf-8")
    original_iterdir = Path.iterdir
    original_read_text = Path.read_text
    denied = []

    def iterdir(folder):
        if folder == proc / "fd":
            denied.append(folder)
            if state == "race":
                (proc / "stat").write_text("81 (codex) Z 1", encoding="utf-8")
            raise PermissionError("blocked fd")
        if folder == proc / "task" and state == "task":
            raise PermissionError("blocked task")
        return original_iterdir(folder)

    def read_text(file, *args, **kwargs):
        if file == proc / "stat" and state == "stat":
            raise PermissionError("blocked stat")
        return original_read_text(file, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(Path, "read_text", read_text)
    if state in {"Z", "X", "x", "race"}:
        assert archive.tidy(dry_run=False) == 0
        assert calls == [(home, ORIGINAL, None)]
        assert len(denied) == int(state == "race")
    else:
        with pytest.raises(PermissionError, match="blocked fd"):
            archive.tidy(dry_run=False)
        assert path.exists() and not calls


@pytest.mark.parametrize("step", ["fd", "descriptor", "cwd"])
@pytest.mark.parametrize("outcome", ["exited", "reaped", "alive"])
def test_process_exiting_mid_scan_is_not_a_failure(tmp_path, monkeypatch, step, outcome):
    proc = _make_proc(tmp_path, 81, "codex", ["codex"])
    (proc / "task" / "81").mkdir(parents=True)
    (proc / "fd" / "3").write_text("", encoding="utf-8")
    (proc / "stat").write_text("81 (codex) S 1", encoding="utf-8")
    original_iterdir = Path.iterdir

    def deny():
        if outcome == "exited":
            (proc / "stat").write_text("81 (codex) Z 1", encoding="utf-8")
        elif outcome == "reaped":
            shutil.rmtree(proc)
        raise PermissionError("blocked")

    def iterdir(folder):
        if step == "fd" and folder == proc / "fd":
            deny()
        return original_iterdir(folder)

    def readlink(path, *args, **kwargs):
        target = proc / "cwd" if step == "cwd" else proc / "fd" / "3"
        if step != "fd" and Path(path) == target:
            deny()
        raise FileNotFoundError(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(archive.os, "readlink", readlink)
    if outcome == "alive":
        with pytest.raises(PermissionError, match="blocked"):
            archive._process_activity(proc)
    else:
        assert archive._process_activity(proc) == (set(), None)


def test_reused_pid_is_not_judged_by_the_old_stat(tmp_path, monkeypatch):
    proc = _make_proc(tmp_path, 81, "codex", ["codex"])
    (proc / "task" / "81").mkdir(parents=True)
    (proc / "stat").write_text("81 (codex) Z 1", encoding="utf-8")
    original_iterdir = Path.iterdir

    def iterdir(folder):
        if folder == proc / "task":
            # The zombie is reaped and a new process takes its PID.
            (proc / "stat").write_text("81 (codex) S 1", encoding="utf-8")
        return original_iterdir(folder)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert not archive._finished(proc)
