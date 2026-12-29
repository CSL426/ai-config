"""What a session hears at SessionStart about itself: an old binary in its own pane."""

import json
import os
from pathlib import Path

import pytest

from ai_config import memory_hooks, pane_agents, session_notices

PANE = "w1:p3"


def _proc(root: Path, pid: int, *, comm: str, ppid: int, exe: "Path | None" = None,
          environ: "dict[str, str] | None" = None) -> None:
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "comm").write_text(comm + "\n", encoding="utf-8")
    (entry / "cmdline").write_bytes(comm.encode() + b"\0")
    (entry / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 1 0\n", encoding="utf-8")
    if environ is not None:
        (entry / "environ").write_bytes(
            b"\0".join(f"{k}={v}".encode() for k, v in environ.items()) + b"\0"
        )
    if exe is not None:
        (entry / "exe").symlink_to(exe)


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A Claude 2.1.340 in PANE, its hook two processes below it, 2.1.345 installed."""
    if os.name == "nt":
        pytest.skip("needs symlinks for the fake /proc")
    proc = tmp_path / "proc"
    versions = tmp_path / "share" / "claude" / "versions"
    versions.mkdir(parents=True)
    old, new = versions / "2.1.340", versions / "2.1.345"
    old.write_text("", encoding="utf-8")
    new.write_text("", encoding="utf-8")
    launcher = tmp_path / "bin" / "claude"
    launcher.parent.mkdir()
    launcher.symlink_to(new)
    env = {"HERDR_PANE_ID": PANE}
    _proc(proc, 801, comm="claude", ppid=1, exe=old, environ=env)
    _proc(proc, 850, comm="sh", ppid=801, environ=env)
    _proc(proc, 900, comm="acg", ppid=850, environ=env)
    claude_home = tmp_path / ".claude"
    (claude_home / "sessions").mkdir(parents=True)
    (claude_home / "sessions" / "801.json").write_text(
        json.dumps({"pid": 801, "sessionId": "s-1", "version": "2.1.340"}), encoding="utf-8",
    )
    monkeypatch.setattr(pane_agents, "PROC_ROOT", proc)
    monkeypatch.setattr(pane_agents, "_resolve_binary", lambda kind, binary: str(launcher))
    monkeypatch.setattr(pane_agents.subprocess, "run", lambda *a, **k: pytest.fail("no subprocess in a hook"))
    monkeypatch.setenv("HERDR_PANE_ID", PANE)
    return {"proc": proc, "claude_home": claude_home, "launcher": launcher, "new": new, "old": old}


def _line(host: dict, **overrides) -> str:
    kwargs = {"proc_root": host["proc"], "claude_home": host["claude_home"], "self_pid": 900,
              "socket_path": "", **overrides}
    return session_notices.stale_line(pane_agents.CLAUDE, **kwargs)


def test_an_old_claude_in_its_own_pane_is_told_how_to_restart(host: dict) -> None:
    line = _line(host)

    assert "2.1.340" in line and "2.1.345" in line
    assert f"acg agents restart {PANE}" in line


def test_nothing_when_current(host: dict) -> None:
    host["launcher"].unlink()
    host["launcher"].symlink_to(host["old"])

    assert _line(host) == ""


def test_nothing_when_the_pane_process_is_not_this_hooks_ancestor(host: dict) -> None:
    # 窗格裡找到的 claude 不是叫這個 hook 的那個:可能是別的行程,不替它說話
    assert _line(host, self_pid=801 + 10_000) == ""


def test_a_child_session_is_not_the_panes_own(host: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """`claude -p` run from the pane's Claude inherits its pane id."""
    env = {"HERDR_PANE_ID": PANE}
    _proc(host["proc"], 910, comm="claude", ppid=850, environ=env)
    (host["proc"] / "910" / "cmdline").write_bytes(b"claude\0-p\0hi\0")
    _proc(host["proc"], 920, comm="acg", ppid=910, environ=env)
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    assert session_notices.is_the_panes_own(pane_agents.CLAUDE, self_pid=900)
    assert not session_notices.is_the_panes_own(pane_agents.CLAUDE, self_pid=920)

    from ai_config import helper_watch

    asked: list = []
    monkeypatch.setattr(helper_watch, "ensure_running", asked.append)
    for pid in (900, 920):
        monkeypatch.setattr(session_notices.os, "getpid", lambda pid=pid: pid)
        memory_hooks._look_after_helpers({"hook_event_name": "SessionStart", "session_id": f"s-{pid}"})
    assert asked == ["s-900", ""]

    # 同一個 Claude 跑 codex exec:hook 往上找得到窗格的 Claude,但這是 Codex 的對話
    monkeypatch.setattr(session_notices.os, "getpid", lambda: 900)
    monkeypatch.setattr(memory_hooks, "SESSION_NOTICES", (memory_hooks._look_after_helpers,))
    session_notices.collect(pane_agents.CODEX, {"hook_event_name": "SessionStart", "session_id": "codex-1"})
    assert asked == ["s-900", "", ""]


def test_nothing_outside_herdr_or_without_proc(host: dict, monkeypatch: pytest.MonkeyPatch,
                                               tmp_path: Path) -> None:
    monkeypatch.delenv("HERDR_PANE_ID")
    assert _line(host) == ""
    monkeypatch.setenv("HERDR_PANE_ID", PANE)
    assert _line(host, proc_root=tmp_path / "no-proc") == ""


def test_nothing_when_the_installed_version_is_unknown(host: dict,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pane_agents, "_resolve_binary", lambda kind, binary: None)

    assert _line(host) == ""


def test_the_claude_hook_says_it_only_at_session_start(
    host: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(session_notices, "stale_line", lambda kind, **_: f"old {kind.name}")

    memory_hooks._announce_stale_agent({"hook_event_name": "UserPromptSubmit"})
    assert capsys.readouterr().out == ""
    memory_hooks._announce_stale_agent({"hook_event_name": "SessionStart", "source": "clear"})
    assert capsys.readouterr().out.strip() == "old claude"


def test_a_failing_check_never_reaches_the_journal_repair(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(kind, **_):
        raise OSError("proc vanished")

    monkeypatch.setattr(session_notices, "stale_line", boom)
    memory_hooks._announce_stale_agent({"hook_event_name": "SessionStart"})
    assert capsys.readouterr().out == ""


def _notices(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
             args: list[str], payload: dict) -> str:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert session_notices.run(args) == 0
    return capsys.readouterr().out


def test_codex_hears_the_same_notices_as_claude_as_context(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(memory_hooks, "SESSION_NOTICES", (lambda value: print("acg:上次自動更新失敗"),))
    monkeypatch.setattr(session_notices, "stale_line", lambda kind, **_: f"acg:舊版 {kind.name}")

    out = _notices(monkeypatch, capsys, ["codex"], {"hook_event_name": "SessionStart", "cwd": "/x"})

    context = json.loads(out)["hookSpecificOutput"]
    assert context["hookEventName"] == "SessionStart"
    assert context["additionalContext"] == "acg:上次自動更新失敗\nacg:舊版 codex"


def test_silence_when_there_is_nothing_to_say_or_it_is_not_session_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(memory_hooks, "SESSION_NOTICES", (lambda value: print("x"),))
    monkeypatch.setattr(session_notices, "stale_line", lambda kind, **_: "")

    assert _notices(monkeypatch, capsys, ["agy"], {"hook_event_name": "UserPromptSubmit"}) == ""
    assert _notices(monkeypatch, capsys, ["claude"], {"hook_event_name": "SessionStart"}) == ""
    monkeypatch.setattr(memory_hooks, "SESSION_NOTICES", ())
    assert _notices(monkeypatch, capsys, ["agy"], {"hook_event_name": "SessionStart"}) == ""


def test_one_broken_notice_does_not_silence_the_others(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def broken(value):
        raise ValueError("bad state file")

    monkeypatch.setattr(memory_hooks, "SESSION_NOTICES", (broken, lambda value: print("acg:repo 停了")))
    monkeypatch.setattr(session_notices, "stale_line", lambda kind, **_: "")

    out = _notices(monkeypatch, capsys, ["codex"], {"hook_event_name": "SessionStart"})

    assert json.loads(out)["hookSpecificOutput"]["additionalContext"] == "acg:repo 停了"


def test_claude_runs_the_same_notice_list(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    # Claude 的 hook 跟 Codex/agy 走同一份清單,新增一則提醒不會只到一邊
    source = inspect.getsource(memory_hooks.run)
    assert "SESSION_NOTICES" in source
    for notice in memory_hooks.SESSION_NOTICES:
        assert notice.__name__ not in source


def test_a_nested_session_is_not_told_about_the_one_that_started_it(host: dict) -> None:
    # `claude -p` 在窗格裡跑:繼承了 HERDR_PANE_ID,但舊的是外面那個,不是它
    _proc(host["proc"], 870, comm="claude", ppid=801, exe=host["new"], environ={"HERDR_PANE_ID": PANE})
    (host["proc"] / "850" / "stat").write_text("850 (sh) S 870 1 1 0\n", encoding="utf-8")

    assert _line(host) == ""
