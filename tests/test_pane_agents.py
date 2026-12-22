"""Unit tests for ai_config.pane_agents (per-kind facts, /proc inspection, versions, fixtures)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ai_config import messaging, pane_agents

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "panes"


def _make_proc(
    proc_root: Path,
    pid: int,
    *,
    comm: str = "",
    cmdline: list[str] | None = None,
    environ: dict[str, str] | None = None,
    exe_target: Path | str | None = None,
    fds: dict[int, Path | str] | None = None,
    ppid: int | None = None,
) -> Path:
    entry = proc_root / str(pid)
    entry.mkdir(parents=True, exist_ok=True)
    if comm:
        (entry / "comm").write_text(comm + "\n", encoding="utf-8")
    if cmdline is not None:
        (entry / "cmdline").write_bytes(b"\0".join(arg.encode("utf-8") for arg in cmdline) + b"\0")
    if environ is not None:
        raw_env = b"\0".join(f"{k}={v}".encode() for k, v in environ.items()) + b"\0"
        (entry / "environ").write_bytes(raw_env)
    if exe_target is not None:
        (entry / "exe").symlink_to(exe_target)
    if fds is not None:
        fd_dir = entry / "fd"
        fd_dir.mkdir(exist_ok=True)
        for num, target in fds.items():
            (fd_dir / str(num)).symlink_to(target)
    if ppid is not None:
        (entry / "stat").write_text(f"{pid} ({comm or 'proc'}) S {ppid} 1 1 0\n", encoding="utf-8")
    return entry


# --- Per-kind facts -------------------------------------------------------


def test_kind_facts_match_verified_spec() -> None:
    assert (pane_agents.CLAUDE.name, pane_agents.CLAUDE.prompt_marker,
            pane_agents.CLAUDE.new_command, pane_agents.CLAUDE.exit_command) == (
        "claude", "❯", "/clear", "/exit",
    )
    assert (pane_agents.CODEX.name, pane_agents.CODEX.prompt_marker,
            pane_agents.CODEX.new_command, pane_agents.CODEX.exit_command,
            pane_agents.CODEX.clear_draft_key) == (
        "codex", "›", "/new", "/exit", "ctrl+u",
    )
    assert (pane_agents.AGY.name, pane_agents.AGY.prompt_marker,
            pane_agents.AGY.new_command, pane_agents.AGY.exit_command,
            pane_agents.AGY.clear_draft_key) == (
        "agy", ">", "/clear", "/exit", "ctrl+u",
    )
    assert pane_agents.get_kind("CLAUDE") is pane_agents.CLAUDE
    assert pane_agents.get_kind(pane_agents.CODEX) is pane_agents.CODEX
    assert pane_agents.get_kind("unknown") is None


# --- resume_argv & resume_command -----------------------------------------


def test_resume_argv_and_shell_command_across_kinds() -> None:
    sid = "019a1234-5678-7abc-def0-123456789abc"

    assert pane_agents.CLAUDE.resume_argv(sid) == ["claude", "-r", sid]
    assert pane_agents.CLAUDE.resume_argv(sid, rc=True) == ["claude", "-r", sid, "--rc"]
    assert pane_agents.CLAUDE.resume_command(sid, rc=True) == f"claude -r {sid} --rc"

    # Codex uses `command codex` to bypass user shell wrapper functions and preserves both env vars.
    codex_argv = pane_agents.CODEX.resume_argv(
        sid, home="/home/user/.codex-work", sqlite_home="/home/user/.codex",
    )
    assert codex_argv == [
        "CODEX_HOME=/home/user/.codex-work",
        "CODEX_SQLITE_HOME=/home/user/.codex",
        "command", "codex", "resume", sid,
    ]
    assert pane_agents.CODEX.resume_command(
        sid, home="/home/user/.codex-work", sqlite_home="/home/user/.codex",
    ) == (
        f"CODEX_HOME=/home/user/.codex-work CODEX_SQLITE_HOME=/home/user/.codex "
        f"command codex resume {sid}"
    )

    # Paths with spaces quote only the value so POSIX shells keep it as an env assignment.
    spaced = pane_agents.CODEX.resume_command(
        sid, home="/home/user/my codex", sqlite_home="/home/user/shared sqlite",
    )
    assert spaced == (
        f"CODEX_HOME='/home/user/my codex' CODEX_SQLITE_HOME='/home/user/shared sqlite' "
        f"command codex resume {sid}"
    )

    # Without env overrides, Codex still bypasses wrapper functions.
    assert pane_agents.CODEX.resume_argv(sid) == ["command", "codex", "resume", sid]

    assert pane_agents.AGY.resume_argv(sid) == ["agy", f"--conversation={sid}"]
    assert pane_agents.AGY.resume_command(sid) == f"agy --conversation={sid}"


@pytest.mark.parametrize("bad_session", ["", "   ", "-r", "--help", "id with space", "id\nrm -rf /"])
def test_resume_argv_rejects_invalid_session_ids(bad_session: str) -> None:
    with pytest.raises(ValueError):
        pane_agents.CLAUDE.resume_argv(bad_session)
    with pytest.raises(ValueError):
        pane_agents.CODEX.resume_argv(bad_session)
    with pytest.raises(ValueError):
        pane_agents.AGY.resume_argv(bad_session)


def test_resume_argv_rejects_newline_in_codex_env_values() -> None:
    with pytest.raises(ValueError, match="CODEX_HOME"):
        pane_agents.CODEX.resume_argv("sess-1", home="/tmp/a\nwhoami")
    with pytest.raises(ValueError, match="CODEX_SQLITE_HOME"):
        pane_agents.CODEX.resume_argv("sess-1", sqlite_home="/tmp/a\r\nwhoami")


def test_resume_argv_for_pid_reads_codex_env_and_claude_rc(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    _make_proc(
        proc, 2001,
        comm="codex",
        environ={
            "HERDR_PANE_ID": "w1:p2",
            "CODEX_HOME": "/home/user/.codex-alt",
            "CODEX_SQLITE_HOME": "/home/user/.codex",
        },
    )
    assert pane_agents.codex_env(2001, proc_root=proc) == {
        "CODEX_HOME": "/home/user/.codex-alt",
        "CODEX_SQLITE_HOME": "/home/user/.codex",
    }
    assert pane_agents.resume_argv_for_pid(
        pane_agents.CODEX, "019a-1", pid=2001, proc_root=proc,
    ) == [
        "CODEX_HOME=/home/user/.codex-alt",
        "CODEX_SQLITE_HOME=/home/user/.codex",
        "command", "codex", "resume", "019a-1",
    ]
    # Explicit home override keeps CODEX_SQLITE_HOME from /proc while switching CODEX_HOME.
    assert pane_agents.resume_argv_for_pid(
        pane_agents.CODEX, "019a-1", pid=2001, home="/home/user/.codex-other", proc_root=proc,
    ) == [
        "CODEX_HOME=/home/user/.codex-other",
        "CODEX_SQLITE_HOME=/home/user/.codex",
        "command", "codex", "resume", "019a-1",
    ]

    # Claude keeps --rc when sessions/<pid>.json had bridgeSessionId.
    claude_home = tmp_path / ".claude"
    (claude_home / "sessions").mkdir(parents=True)
    (claude_home / "sessions" / "3001.json").write_text(
        json.dumps({"pid": 3001, "sessionId": "cl-1", "bridgeSessionId": "bridge-9"}),
        encoding="utf-8",
    )
    assert pane_agents.resume_argv_for_pid(
        pane_agents.CLAUDE, "cl-1", pid=3001, claude_home=claude_home,
    ) == ["claude", "-r", "cl-1", "--rc"]
    assert pane_agents.resume_argv_for_pid(
        pane_agents.CLAUDE, "cl-1", pid=3001, rc=False, claude_home=claude_home,
    ) == ["claude", "-r", "cl-1"]


# --- pickup_text ----------------------------------------------------------


def test_pickup_text_per_kind() -> None:
    assert pane_agents.CLAUDE.pickup_text() == "/acg:pickup"
    assert pane_agents.CLAUDE.pickup_text("gui-redesign") == "/acg:pickup gui-redesign"
    assert pane_agents.CLAUDE.pickup_text("x; rm -rf ~") == "/acg:pickup 'x; rm -rf ~'"

    for kind in (pane_agents.CODEX, pane_agents.AGY):
        text = kind.pickup_text("pane-agents")
        assert "acg memory handoff claim pane-agents" in text
        quoted = kind.pickup_text("x; rm -rf ~")
        assert "'x; rm -rf ~'" in quoted
        with pytest.raises(ValueError, match="交接線名稱"):
            kind.pickup_text("")
        with pytest.raises(ValueError, match="換行"):
            kind.pickup_text("line1\nline2")


# --- input_empty (delegates to messaging.input_empty on real fixtures) ----


@pytest.mark.parametrize(("fixture_name", "kind", "expected"), [
    ("agy-empty.ansi", pane_agents.AGY, True),
    ("agy-draft.ansi", pane_agents.AGY, False),
    ("agy-busy.ansi", pane_agents.AGY, True),
    ("agy-empty-after-ctrlu.ansi", pane_agents.AGY, True),
    ("codex-empty.ansi", pane_agents.CODEX, True),
    ("codex-draft.ansi", pane_agents.CODEX, False),
    ("codex-busy.ansi", pane_agents.CODEX, True),
])
def test_input_empty_on_real_pane_fixtures(
    fixture_name: str, kind: pane_agents.Kind, expected: bool,
) -> None:
    screen = (FIXTURES / fixture_name).read_text(encoding="utf-8")
    assert pane_agents.input_empty(screen, kind) is expected
    assert pane_agents.input_empty(screen, kind.name) is expected


def test_input_empty_delegates_to_messaging(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []

    def spy(screen: str, tool: str = "claude") -> bool:
        seen.append((screen, tool))
        return True

    monkeypatch.setattr(messaging, "input_empty", spy)
    assert pane_agents.input_empty("screen-text", pane_agents.CODEX) is True
    assert seen == [("screen-text", "codex")]


# --- Codex /status parser -------------------------------------------------


@pytest.mark.parametrize(("screen", "expected"), [
    (
        "╭──────────────────────────────────────────────────────╮\n"
        "│  Model:       gpt-5.4                                │\n"
        "│  \x1b[2mSession:\x1b[0m     \x1b[1m019a1234-5678-7abc-def0-123456789abc\x1b[0m │\n"
        "╰──────────────────────────────────────────────────────╯\n",
        "019a1234-5678-7abc-def0-123456789abc",
    ),
    (
        "  Session: 019A1234-5678-7ABC-DEF0-123456789ABC\n",
        "019a1234-5678-7abc-def0-123456789abc",
    ),
    # Codex 0.174.0 Session tab selected item (›) and narrow-pane line wrap
    (
        "  › Session:\n    019a1234-5678-7abc-def0-123456789abc\n",
        "019a1234-5678-7abc-def0-123456789abc",
    ),
    # Multiple /status cards in scrollback -> pick the latest one
    (
        "│ Session: 019a0000-0000-7000-8000-000000000001 │\n"
        "› /new\n"
        "│ Session ID: 019a0000-0000-7000-8000-000000000002 │\n",
        "019a0000-0000-7000-8000-000000000002",
    ),
    ("│ Session: (none) │\n", ""),
    ("unrelated screen output\n", ""),
])
def test_parse_codex_status_session(screen: str, expected: str) -> None:
    assert pane_agents.parse_codex_status_session(screen) == expected


# --- Fake /proc: pane_pid, session_id, agy presence lock, Claude record ---


def _locks(tmp_path: Path, *stems: str) -> Path:
    home = tmp_path / "agy"
    (home / "presence").mkdir(parents=True)
    for stem in stems:
        (home / "presence" / f"{stem}.lock").write_text("", encoding="utf-8")
    return home


def test_agy_presence_without_proc_asks_the_os_who_holds_each_lock(tmp_path: Path) -> None:
    home = _locks(tmp_path, "conv-a", "conv-b", "conv-old")
    held = {"conv-a": {10, 11}, "conv-b": {4242}, "conv-old": set()}

    found = pane_agents.agy_presence_session(
        4242, proc_root=tmp_path / "no-proc", agy_home=home,
        holders=lambda lock: held[lock.stem],
    )

    assert found == "conv-b"


def test_agy_presence_without_proc_gives_nothing_unless_exactly_one_lock_matches(tmp_path: Path) -> None:
    home = _locks(tmp_path, "conv-a", "conv-b")
    both = {"conv-a": {4242}, "conv-b": {4242}}
    nobody = {"conv-a": {1}, "conv-b": {2}}

    def ask(held):
        return pane_agents.agy_presence_session(
            4242, proc_root=tmp_path / "no-proc", agy_home=home, holders=lambda lock: held[lock.stem],
        )

    assert ask(both) == ""
    assert ask(nobody) == ""
    # 作業系統答不出來(None)不能當成「沒人握著」也不能當成命中
    assert pane_agents.agy_presence_session(
        4242, proc_root=tmp_path / "no-proc", agy_home=home, holders=lambda lock: None,
    ) == ""
    assert pane_agents.agy_presence_session(
        4242, proc_root=tmp_path / "no-proc", agy_home=tmp_path / "missing", holders=lambda lock: {4242},
    ) == ""


def test_agy_presence_prefers_proc_when_it_exists(tmp_path: Path) -> None:
    home = _locks(tmp_path, "conv-a")
    proc = tmp_path / "proc"
    _make_proc(proc, 7, comm="agy", cmdline=["agy"], environ={})

    # /proc 在就走 /proc:這個 pid 沒開任何鎖,就算詢問函式說它握著也不採用
    assert pane_agents.agy_presence_session(
        7, proc_root=proc, agy_home=home, holders=lambda lock: {7},
    ) == ""


def test_pane_pid_maps_pane_and_filters_helpers_and_sessions(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    sock_a = "/run/herdr/default.sock"
    sock_b = "/run/herdr/other.sock"

    # Non-agent shell and helper child in the same pane must be ignored.
    _make_proc(proc, 100, comm="bash", cmdline=["-bash"],
               environ={"HERDR_PANE_ID": "w1:p2", "HERDR_SOCKET_PATH": sock_a})
    _make_proc(proc, 101, comm="codex-code-mode", cmdline=["codex-code-mode-host"],
               environ={"HERDR_PANE_ID": "w1:p2", "HERDR_SOCKET_PATH": sock_a})
    _make_proc(proc, 102, comm="codex", cmdline=["codex", "app-server"],
               environ={"HERDR_PANE_ID": "w1:p2", "HERDR_SOCKET_PATH": sock_a})
    _make_proc(proc, 103, comm="codex", cmdline=["codex"],
               environ={"HERDR_PANE_ID": "w1:p2", "HERDR_SOCKET_PATH": sock_a})
    # Same pane id in a different herdr session must not collide when socket_path is given.
    _make_proc(proc, 104, comm="codex", cmdline=["codex"],
               environ={"HERDR_PANE_ID": "w1:p2", "HERDR_SOCKET_PATH": sock_b})
    # Node-wrapped Claude process in another pane.
    _make_proc(
        proc, 200, comm="node", cmdline=["node", "/opt/lib/@anthropic-ai/claude-code/cli.js"],
        environ={"HERDR_PANE_ID": "w1:p1", "HERDR_SOCKET_PATH": sock_a},
    )

    assert pane_agents.pane_pid("w1:p2", pane_agents.CODEX, socket_path=sock_a, proc_root=proc) == 103
    assert pane_agents.pane_pid("w1:p2", pane_agents.CODEX, socket_path=sock_b, proc_root=proc) == 104
    assert pane_agents.pane_pid("w1:p1", pane_agents.CLAUDE, socket_path=sock_a, proc_root=proc) == 200
    assert pane_agents.pane_pid("w1:p9", pane_agents.AGY, socket_path=sock_a, proc_root=proc) is None


def test_proc_helpers_return_empty_when_proc_missing_or_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "no-such-proc"
    assert pane_agents.pane_pid("w1:p1", pane_agents.CLAUDE, proc_root=missing) is None
    assert pane_agents.process_environ(123, proc_root=missing) == {}
    assert pane_agents.codex_env(123, proc_root=missing) == {}
    assert pane_agents.agy_presence_session(123, proc_root=missing) == ""
    assert pane_agents.running_version(pane_agents.CODEX, 123, proc_root=missing) == ""

    monkeypatch.setattr(pane_agents.os, "name", "nt")
    assert pane_agents.pane_pid("w1:p1", pane_agents.CODEX) is None
    assert pane_agents.codex_env(123) == {}
    assert pane_agents.running_version(pane_agents.CODEX, 123) == ""


@pytest.mark.skipif(os.name == "nt", reason="Windows has no /proc; production never reads one there")
def test_session_id_prefers_herdr_then_claude_record_and_agy_presence_lock(tmp_path: Path) -> None:
    claude_home = tmp_path / ".claude"
    (claude_home / "sessions").mkdir(parents=True)
    (claude_home / "sessions" / "501.json").write_text(
        json.dumps({"pid": 501, "sessionId": "cl-from-file", "version": "2.1.337"}),
        encoding="utf-8",
    )

    # 1. herdr agent_session always wins over local files.
    assert pane_agents.session_id(
        {"agent": "claude", "agent_session": {"kind": "id", "value": "cl-from-herdr"}},
        pid=501, claude_home=claude_home,
    ) == "cl-from-herdr"

    # 2. Claude falls back to ~/.claude/sessions/<pid>.json.
    assert pane_agents.session_id(
        {"agent": "claude"}, pid=501, claude_home=claude_home,
    ) == "cl-from-file"

    # 3. Codex without agent_session returns "" (does not type /status).
    assert pane_agents.session_id({"agent": "codex"}, pid=502) == ""

    # 4. agy reads conversation id from open fd symlink to presence/<id>.lock.
    agy_home = tmp_path / ".gemini" / "antigravity-cli"
    presence = agy_home / "presence"
    presence.mkdir(parents=True)
    lock_file = presence / "conv-00001111.lock"
    lock_file.write_text("", encoding="utf-8")
    proc = tmp_path / "proc"
    try:
        _make_proc(proc, 601, comm="agy", fds={3: "/dev/null", 7: lock_file})
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    assert pane_agents.agy_presence_session(601, proc_root=proc, agy_home=agy_home) == "conv-00001111"
    assert pane_agents.session_id(
        {"agent": "agy"}, pid=601, proc_root=proc, agy_home=agy_home,
    ) == "conv-00001111"
    # Live agy presence lock overrides stale herdr:antigravity_cli agent_session (e.g. after /clear).
    assert pane_agents.session_id(
        {"agent": "agy", "agent_session": {"kind": "id", "value": "conv-stale-herdr"}},
        pid=601, proc_root=proc, agy_home=agy_home,
    ) == "conv-00001111"
    # Falls back to herdr agent_session when pid is unavailable (e.g. Windows).
    assert pane_agents.session_id(
        {"agent": "agy", "agent_session": {"kind": "id", "value": "conv-from-herdr"}},
        pid=None, proc_root=proc, agy_home=agy_home,
    ) == "conv-from-herdr"


def test_agy_presence_session_falls_back_to_proc_locks(tmp_path: Path) -> None:
    if not hasattr(os, "major") or not hasattr(os, "minor"):
        pytest.skip("os.major/minor unavailable on this platform")
    agy_home = tmp_path / ".gemini" / "antigravity-cli"
    presence = agy_home / "presence"
    presence.mkdir(parents=True)
    lock_file = presence / "conv-from-locks.lock"
    lock_file.write_text("", encoding="utf-8")
    st = lock_file.stat()
    dev_ino = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"

    proc = tmp_path / "proc"
    _make_proc(proc, 701, comm="agy")
    (proc / "locks").write_text(
        f"1: FLOCK  ADVISORY  WRITE 701 {dev_ino} 0 EOF\n",
        encoding="utf-8",
    )
    assert pane_agents.agy_presence_session(701, proc_root=proc, agy_home=agy_home) == "conv-from-locks"


# --- Versions & staleness -------------------------------------------------


@pytest.mark.parametrize(("exe_path", "kind", "expected"), [
    (
        "/home/user/.codex/packages/standalone/releases/0.174.0-x86_64-unknown-linux-musl/bin/codex",
        pane_agents.CODEX,
        "0.174.0",
    ),
    (
        "/home/user/.codex/packages/standalone/releases/0.175.0-alpha.1-aarch64-apple-darwin/bin/codex",
        pane_agents.CODEX,
        "0.175.0-alpha.1",
    ),
    (
        r"C:\Users\user\.codex\packages\standalone\releases\0.174.0-x86_64-pc-windows-msvc\bin\codex.exe",
        pane_agents.CODEX,
        "0.174.0",
    ),
    (
        "/home/user/.codex/packages/standalone/releases/0.174.0-x86_64-unknown-linux-musl/bin/codex (deleted)",
        pane_agents.CODEX,
        "0.174.0",
    ),
    ("/usr/local/bin/codex", pane_agents.CODEX, ""),
    ("/home/user/.local/share/claude/versions/2.1.339", pane_agents.CLAUDE, "2.1.339"),
    ("/home/user/.local/share/claude/versions/2.1.337 (deleted)", pane_agents.CLAUDE, "2.1.337"),
    ("/home/user/.local/bin/agy.1796707106.old", pane_agents.AGY, ""),
])
def test_parse_exe_version(exe_path: str, kind: pane_agents.Kind, expected: str) -> None:
    assert pane_agents.parse_exe_version(exe_path, kind) == expected


def test_running_and_installed_versions_and_staleness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Claude: running version from sessions/<pid>.json, installed from `claude --version`.
    claude_home = tmp_path / ".claude"
    (claude_home / "sessions").mkdir(parents=True)
    (claude_home / "sessions" / "801.json").write_text(
        json.dumps({"pid": 801, "sessionId": "cl-1", "version": "2.1.337"}),
        encoding="utf-8",
    )
    assert pane_agents.running_version(pane_agents.CLAUDE, 801, claude_home=claude_home) == "2.1.337"

    monkeypatch.setattr(
        pane_agents.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(argv, 0, "2.1.339 (Claude Code)\n", ""),
    )
    inst_claude = pane_agents.installed_version(pane_agents.CLAUDE, binary="/bin/claude")
    assert inst_claude == "2.1.339"
    assert pane_agents.stale("2.1.337", inst_claude) is True
    assert pane_agents.stale("2.1.339", inst_claude) is False
    assert pane_agents.stale("2.1.340", inst_claude) is False

    # Codex: running from /proc/<pid>/exe, installed from resolved symlink target (no subprocess needed).
    old_release = tmp_path / "releases" / "0.173.0-x86_64-unknown-linux-musl" / "bin" / "codex"
    new_release = tmp_path / "releases" / "0.174.0-x86_64-unknown-linux-musl" / "bin" / "codex"
    old_release.parent.mkdir(parents=True)
    new_release.parent.mkdir(parents=True)
    old_release.write_text("", encoding="utf-8")
    new_release.write_text("", encoding="utf-8")
    codex_link = tmp_path / "bin" / "codex"
    codex_link.parent.mkdir()
    proc = tmp_path / "proc"
    try:
        codex_link.symlink_to(new_release)
        _make_proc(proc, 802, comm="codex", exe_target=old_release)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    monkeypatch.setattr(
        pane_agents.subprocess,
        "run",
        lambda *a, **k: pytest.fail("should resolve codex version from symlink without subprocess"),
    )
    run_codex = pane_agents.running_version(pane_agents.CODEX, 802, proc_root=proc)
    inst_codex = pane_agents.installed_version(pane_agents.CODEX, binary=str(codex_link))
    assert (run_codex, inst_codex) == ("0.173.0", "0.174.0")
    assert pane_agents.stale(run_codex, inst_codex) is True

    # Codex fallback to `codex --version` when binary path has no releases/<ver>-<triple>/
    monkeypatch.setattr(
        pane_agents.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(argv, 0, "codex-cli 0.175.0\n", ""),
    )
    assert pane_agents.installed_version(pane_agents.CODEX, binary="/usr/local/bin/codex") == "0.175.0"

    # Claude falls back to /proc/<pid>/exe when sessions/<pid>.json is absent.
    claude_exe = tmp_path / "share" / "claude" / "versions" / "2.1.338"
    claude_exe.parent.mkdir(parents=True)
    claude_exe.write_text("", encoding="utf-8")
    _make_proc(proc, 804, comm="claude", exe_target=claude_exe)
    assert pane_agents.running_version(
        pane_agents.CLAUDE, 804, proc_root=proc, claude_home=claude_home,
    ) == "2.1.338"

    # agy: running version is intentionally unknown -> stale returns None (skipped by --stale).
    monkeypatch.setattr(
        pane_agents.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(argv, 0, "1.5.26\n", ""),
    )
    assert pane_agents.installed_version(pane_agents.AGY, binary="/bin/agy") == "1.5.26"
    assert pane_agents.running_version(pane_agents.AGY, 803, proc_root=proc) == ""
    assert pane_agents.stale("", "1.5.26") is None
    assert pane_agents.stale("0.174.0-alpha.1", "0.174.0") is True
    assert pane_agents.stale("", "") is None


def test_pane_pid_prefers_direct_binary_and_session_owner(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    sock = "/run/herdr/default.sock"
    # Wrapper node process spawns native codex binary -> native binary wins.
    _make_proc(proc, 900, comm="node", cmdline=["node", "/opt/bin/codex"],
               environ={"HERDR_PANE_ID": "w1:p3", "HERDR_SOCKET_PATH": sock})
    _make_proc(proc, 901, comm="codex", cmdline=["codex"], ppid=900,
               environ={"HERDR_PANE_ID": "w1:p3", "HERDR_SOCKET_PATH": sock})
    assert pane_agents.pane_pid("w1:p3", pane_agents.CODEX, socket_path=sock, proc_root=proc) == 901

    # Two Claude processes in same pane -> the one owning sessions/<pid>.json wins.
    claude_home = tmp_path / ".claude"
    (claude_home / "sessions").mkdir(parents=True)
    (claude_home / "sessions" / "910.json").write_text(
        json.dumps({"pid": 910, "sessionId": "cl-main"}), encoding="utf-8",
    )
    _make_proc(proc, 910, comm="claude", cmdline=["claude"],
               environ={"HERDR_PANE_ID": "w1:p4", "HERDR_SOCKET_PATH": sock})
    _make_proc(proc, 911, comm="claude", cmdline=["claude"], ppid=910,
               environ={"HERDR_PANE_ID": "w1:p4", "HERDR_SOCKET_PATH": sock})
    assert pane_agents.pane_pid(
        "w1:p4", pane_agents.CLAUDE, socket_path=sock, proc_root=proc, claude_home=claude_home,
    ) == 910


def test_stale_detects_agy_old_deleted_and_mismatched_exe_paths() -> None:
    # agy in-place update renames the running binary to agy.<digits>.old.
    assert pane_agents.stale(
        running_exe="/home/user/.local/bin/agy.1796707106458690735.old",
        installed_exe="/home/user/.local/bin/agy",
    ) is True
    # Even without installed_exe, a .old or (deleted) running exe is stale.
    assert pane_agents.stale(running_exe="/home/user/.local/bin/agy.1796707106.old") is True
    assert pane_agents.stale(running_exe="/home/user/.local/bin/agy (deleted)") is True
    # Different binary path -> stale even when version strings are empty.
    assert pane_agents.stale(
        "", "1.5.26",
        running_exe="/opt/old/bin/agy",
        installed_exe="/home/user/.local/bin/agy",
    ) is True
    # Matching exe path with no running version -> up to date (False, not None).
    assert pane_agents.stale(
        "", "1.5.26",
        running_exe="/home/user/.local/bin/agy",
        installed_exe="/home/user/.local/bin/agy",
    ) is False
    # Missing running_exe and running version (e.g. Windows without /proc) -> None.
    assert pane_agents.stale(
        "", "1.5.26",
        running_exe="",
        installed_exe="/home/user/.local/bin/agy",
    ) is None


def test_stale_codex_exe_path_safety_net_and_script_wrapper_handling() -> None:
    # Codex exe path differs from realpath(codex) -> stale even if version strings match or are empty.
    assert pane_agents.stale(
        "0.174.0", "0.174.0",
        running_exe="/opt/old/releases/0.174.0-x86_64-unknown-linux-musl/bin/codex",
        installed_exe="/opt/new/releases/0.174.0-x86_64-unknown-linux-musl/bin/codex",
    ) is True
    assert pane_agents.stale(
        "", "0.174.0",
        running_exe="/opt/old/bin/codex",
        installed_exe="/opt/new/bin/codex",
    ) is True
    # Matching exe path and version -> False.
    same = "/opt/releases/0.174.0-x86_64-unknown-linux-musl/bin/codex"
    assert pane_agents.stale("0.174.0", "0.174.0", running_exe=same, installed_exe=same) is False
    # npm wrapper (.js) with matching semver must not false-positive on path mismatch.
    assert pane_agents.stale(
        "0.174.0", "0.174.0",
        running_exe="/opt/node_modules/@openai/codex/vendor/codex",
        installed_exe="/opt/node_modules/@openai/codex/bin/codex.js",
    ) is False


@pytest.mark.skipif(os.name == "nt", reason="Windows has no /proc; production never reads one there")
def test_pane_stale_uses_proc_exe_for_agy_and_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    agy_current = bin_dir / "agy"
    agy_old = bin_dir / "agy.1796707106458690735.old"
    agy_current.write_text("", encoding="utf-8")
    agy_old.write_text("", encoding="utf-8")

    codex_v1 = tmp_path / "releases" / "0.174.0-x86_64-unknown-linux-musl" / "bin" / "codex"
    codex_v2 = tmp_path / "releases" / "0.175.0-x86_64-unknown-linux-musl" / "bin" / "codex"
    codex_v1.parent.mkdir(parents=True)
    codex_v2.parent.mkdir(parents=True)
    codex_v1.write_text("", encoding="utf-8")
    codex_v2.write_text("", encoding="utf-8")
    codex_link = bin_dir / "codex"

    proc = tmp_path / "proc"
    try:
        codex_link.symlink_to(codex_v2)
        _make_proc(proc, 951, comm="agy", exe_target=agy_old)
        _make_proc(proc, 952, comm="agy", exe_target=agy_current)
        _make_proc(proc, 953, comm="codex", exe_target=codex_v1)
        _make_proc(proc, 954, comm="codex", exe_target=codex_v2)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    monkeypatch.setattr(
        pane_agents.subprocess,
        "run",
        lambda *a, **k: pytest.fail("exe-path checks should not spawn --version"),
    )

    assert pane_agents.pane_stale(pane_agents.AGY, 951, binary=str(agy_current), proc_root=proc) is True
    assert pane_agents.pane_stale(pane_agents.AGY, 952, binary=str(agy_current), proc_root=proc) is False
    assert pane_agents.pane_stale(pane_agents.CODEX, 953, binary=str(codex_link), proc_root=proc) is True
    assert pane_agents.pane_stale(pane_agents.CODEX, 954, binary=str(codex_link), proc_root=proc) is False
    assert pane_agents.pane_stale(
        pane_agents.AGY, 951, binary=str(agy_current), proc_root=tmp_path / "missing-proc",
    ) is None


def test_codex_cmdline_session_and_resolve_codex_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pane_fake

    from ai_config import messaging

    pane_fake.route_driver_through_messaging(monkeypatch)
    sid_a = "019a0000-0000-7000-8000-0000000000aa"
    sid_b = "019a0000-0000-7000-8000-0000000000bb"
    proc = tmp_path / "proc"
    _make_proc(proc, 401, comm="codex", cmdline=["codex", "resume", sid_a])
    _make_proc(proc, 402, comm="codex", cmdline=["codex", "resume", sid_b])
    _make_proc(proc, 403, comm="codex", cmdline=["codex", "resume", "--last"])
    _make_proc(proc, 404, comm="codex", cmdline=["codex"])

    assert pane_agents.codex_cmdline_session(401, proc_root=proc) == sid_a
    assert pane_agents.codex_cmdline_session(402, proc_root=proc) == sid_b
    assert pane_agents.codex_cmdline_session(403, proc_root=proc) == ""
    assert pane_agents.codex_cmdline_session(404, proc_root=proc) == ""

    proj_other = tmp_path / "other"
    proj_here = tmp_path / "here"
    proj_other.mkdir()
    proj_here.mkdir()

    # 1. Cmdline match wins even when HERDR_PANE_ID is poisoned to w4:p4 (shared app-server).
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agents": [
            {
                "pane_id": "w4:p4", "agent": "codex", "agent_status": "idle",
                "cwd": str(proj_other), "agent_session": {"value": sid_a},
            },
            {
                "pane_id": "w1:p1G", "agent": "codex", "agent_status": "working",
                "cwd": str(proj_here),
            },
        ]}},
    )
    pids = {"w4:p4": 401, "w1:p1G": 402}
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: pids.get(pane))
    monkeypatch.setattr(
        pane_agents, "codex_cmdline_session",
        lambda pid, *, proc_root=proc: (sid_a if pid == 401 else sid_b if pid == 402 else ""),
    )
    assert pane_agents.resolve_codex_pane(sid_b, fallback_pane="w4:p4", cwd=proj_here) == "w1:p1G"

    # 2. Fresh non-resumed Codex pane resolves uniquely via working status + cwd,
    # even when another idle pane has a misattributed herdr:codex session.
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agents": [
            {
                "pane_id": "w4:p4", "agent": "codex", "agent_status": "idle",
                "cwd": str(proj_other), "agent_session": {"value": sid_b},
            },
            {
                "pane_id": "w1:p1G", "agent": "codex", "agent_status": "working",
                "cwd": str(proj_here),
            },
        ]}},
    )
    monkeypatch.setattr(pane_agents, "codex_cmdline_session", lambda pid, **k: "")
    assert pane_agents.resolve_codex_pane(sid_b, fallback_pane="w4:p4", cwd=proj_here) == "w1:p1G"

    # 3. Ambiguous: two fresh Codex panes simultaneously working in the same cwd -> ''.
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agents": [
            {"pane_id": "w1:pA", "agent": "codex", "agent_status": "working", "cwd": str(proj_here)},
            {"pane_id": "w1:pB", "agent": "codex", "agent_status": "working", "cwd": str(proj_here)},
        ]}},
    )
    assert pane_agents.resolve_codex_pane(sid_b, fallback_pane="w1:pA", cwd=proj_here) == ""


def test_codex_rollout_cwd_and_verify_codex_session_cwd(tmp_path: Path) -> None:
    sid = "019a0000-0000-7000-8000-0000000000cc"
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()

    real_sessions = tmp_path / ".codex" / "sessions" / "2026" / "12" / "08"
    real_sessions.mkdir(parents=True)
    rollout = real_sessions / f"rollout-2026-12-08T17-00-00-{sid}.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": str(proj_a)}})
        + "\n"
        + json.dumps({"type": "event_msg", "payload": {"text": "hi"}})
        + "\n",
        encoding="utf-8",
    )

    alt_home = tmp_path / ".codex-alt"
    alt_home.mkdir()
    try:
        (alt_home / "sessions").symlink_to(tmp_path / ".codex" / "sessions")
        lookup_home = alt_home
    except OSError:
        lookup_home = tmp_path / ".codex"

    assert pane_agents.codex_rollout_cwd(sid, codex_home=lookup_home) == str(proj_a)
    assert pane_agents.codex_rollout_cwd("not-a-uuid*", codex_home=lookup_home) == ""

    ok, rcwd, pcwd = pane_agents.verify_codex_session_cwd(
        sid, {"agent": "codex", "cwd": str(proj_a)}, codex_home=lookup_home,
    )
    assert ok is True and rcwd == str(proj_a) and pcwd == str(proj_a)

    ok_bad, rcwd_bad, pcwd_bad = pane_agents.verify_codex_session_cwd(
        sid, {"agent": "codex", "foreground_cwd": str(proj_b)}, codex_home=lookup_home,
    )
    assert ok_bad is False and rcwd_bad == str(proj_a) and pcwd_bad == str(proj_b)

    ok_missing, rcwd_m, pcwd_m = pane_agents.verify_codex_session_cwd(
        "019a0000-0000-7000-8000-0000000000ff",
        {"agent": "codex", "cwd": str(proj_a)},
        codex_home=lookup_home,
    )
    assert ok_missing is False and rcwd_m == "" and pcwd_m == str(proj_a)


# --- Background jobs that inherited the pane -------------------------------

PANE_ENV = {"HERDR_PANE_ID": "w4:p1", "HERDR_SOCKET_PATH": "/s"}


def _running(proc: Path, pid: int, argv: list[str], *, ppid: int, started: int, foreground: bool) -> None:
    entry = _make_proc(proc, pid, comm=argv[0], cmdline=argv, environ=PANE_ENV)
    fields = ["S", str(ppid), str(pid), str(pid), "34816", str(pid if foreground else -1), *["0"] * 13, str(started)]
    (entry / "stat").write_text(f"{pid} ({argv[0]}) {' '.join(fields)}\n", encoding="utf-8")


@pytest.mark.parametrize(("background", "foreground"), [
    (["claude", "-p", "--model", "haiku"], True),      # remember 外掛清空後整理日誌
    (["claude", "-p", "--model", "haiku"], False),     # 讀不到終端機資訊也不能選它
    (["claude", "--resume", "x"], True),               # 看起來像互動的背景行程
])
def test_a_background_claude_with_a_recycled_pid_is_not_the_pane(
    tmp_path: Path, background: list[str], foreground: bool,
) -> None:
    # 2026-12-22:pid 用完從頭編,清空時背景的 claude 編號比窗格的小,被當成窗格換了行程而沒有接手
    proc, home = tmp_path / "proc", tmp_path / "home"
    (home / "sessions").mkdir(parents=True)
    _running(proc, 3826799, ["claude", "--rc"], ppid=7161, started=100, foreground=foreground)
    _running(proc, 938901, background, ppid=1, started=900, foreground=False)
    for pid in (3826799, 938901):
        (home / "sessions" / f"{pid}.json").write_text('{"sessionId": "s"}', encoding="utf-8")

    def found() -> "int | None":
        return pane_agents.pane_pid(
            "w4:p1", pane_agents.CLAUDE, socket_path="/s", proc_root=proc, claude_home=home,
        )

    assert found() == 3826799
    shutil.rmtree(proc / "3826799")
    if "-p" in background:
        assert found() is None


def test_between_equals_the_one_started_first_is_the_pane(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    _running(proc, 4100000, ["codex"], ppid=7161, started=100, foreground=False)
    _running(proc, 1200, ["codex"], ppid=1, started=900, foreground=False)
    assert pane_agents.pane_pid("w4:p1", pane_agents.CODEX, socket_path="/s", proc_root=proc) == 4100000
