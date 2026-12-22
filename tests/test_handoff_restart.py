"""Clearing and picking up again after a handoff, typed in through herdr."""

import json
import subprocess
from datetime import datetime
from types import SimpleNamespace

import pane_fake
import pytest

from ai_config import handoff_restart as hr
from ai_config import pane_agents, pane_driver, paths, processes, transcripts

READ_RECORD = pane_agents.claude_session_record   # fake 會換掉它

OLD = "019a0000-0000-7000-8000-000000000001"


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from ai_config import autoupdate, shared_hooks

    monkeypatch.setattr(autoupdate, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(shared_hooks, "_log", lambda *a, **k: None)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> pane_fake.FakeHerdr:
    return pane_fake.install(monkeypatch)


@pytest.fixture
def waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "_require_pending", lambda *a: None)


@pytest.fixture
def in_pane(monkeypatch: pytest.MonkeyPatch, fake: pane_fake.FakeHerdr) -> list:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    started: list = []
    monkeypatch.setattr(subprocess, "Popen", lambda command, **kwargs: started.append(command))
    return started


@pytest.mark.parametrize(("screen", "empty"), [
    ("● done\n" + "─" * 40 + "\n❯\n" + "─" * 40 + "\n  Model | 90% left\n", True),
    ("● done\n────\n❯ half a sentence\n────\n", False),
    ("❯ [acg 訊息]\n● reply\n────\n❯ \n", True),
    ("no prompt here\n", False),
    # 多行草稿第一行是空的
    ("❯ \n  second line of a draft\n────────────\n", False),
    # Claude Code 在空的輸入框裡用淡色顯示建議的下一句:不是草稿
    ("❯\xa0\x1b[0m\x1b[2m修 restart 再試 /clear\x1b[0m\r\n" + "─" * 20 + "\n", True),
    ("❯\xa0\x1b[0m使用者自己打的字\x1b[0m\r\n" + "─" * 20 + "\n", False),
])
def test_only_an_empty_input_box_counts_as_empty(screen: str, empty: bool) -> None:
    assert hr.input_empty(screen) is empty


def test_it_waits_for_the_turn_to_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    seq = iter(["working", "idle", "working", "idle", "done"])
    monkeypatch.setattr(hr, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(
        pane_driver, "agent", lambda pane, **k: {"agent": "claude", "agent_status": next(seq)},
    )
    # 要連續兩次停著才算這一輪結束
    assert hr._wait_stopped("w1:p1", 60)["agent_status"] == "done"
    assert next(seq, "used up") == "used up"


def test_it_clears_and_picks_up(fake: pane_fake.FakeHerdr, waiting) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")

    hr.restart("w1:p1", "s1", "")

    assert fake.typed_lines("w1:p1") == ["/clear", "/acg:pickup"]


def test_a_draft_in_the_input_box_stops_it_before_typing(fake: pane_fake.FakeHerdr, waiting) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1", draft="something the user was typing")

    with pytest.raises(hr.RestartError, match="草稿"):
        hr.restart("w1:p1", "s1", "")
    assert fake.submitted == []


def test_no_pickup_when_clear_did_not_start_a_new_conversation(fake: pane_fake.FakeHerdr, waiting) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    fake.on_submit = lambda pane, line: line == "/clear"

    with pytest.raises(hr.RestartError, match="沒有接著 pickup"):
        hr.restart("w1:p1", "s1", "")
    assert fake.typed_lines() == ["/clear"]


def test_the_detached_half_types_only_a_pickup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "restart", lambda *a: pytest.fail("ran"))
    assert hr.run_detached(["w1:p1", "", "t"]) == 1
    # 線名只會變成 /acg:pickup 的引數,不會變成別的指令
    assert hr.pickup_command("x; rm -rf ~") == "/acg:pickup 'x; rm -rf ~'"


def test_outside_herdr_it_says_to_clear_by_hand(fake: pane_fake.FakeHerdr) -> None:
    with pytest.raises(hr.RestartError, match="不在 herdr"):
        hr.schedule()


def test_unsupported_kind_or_nameless_codex_agy_restart_is_refused(
    fake: pane_fake.FakeHerdr, in_pane: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane = fake.add("w1:p1", kind="pi", real="x")
    with pytest.raises(hr.RestartError, match="不是支援的 agent"):
        hr.schedule("t")

    monkeypatch.setenv("CODEX_THREAD_ID", OLD)
    monkeypatch.setattr(pane_agents, "resolve_codex_pane", lambda thread, fallback_pane="": "w1:p1")
    for kind in ("codex", "agy"):
        pane.kind = kind
        with pytest.raises(hr.RestartError, match="交接線名稱"):
            hr.schedule("")
    assert in_pane == []


def test_codex_and_agy_schedule_with_their_own_ids(
    fake: pane_fake.FakeHerdr, in_pane: list, waiting, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane = fake.add("w1:p1", kind="codex", status="working", real=OLD)
    monkeypatch.setattr(pane_agents, "resolve_codex_pane", lambda thread, fallback_pane="": "w1:p1")
    monkeypatch.setenv("CODEX_THREAD_ID", OLD)
    assert hr.schedule("fix-flow") == "w1:p1"
    assert in_pane[-1][-5:] == ["w1:p1", OLD, "fix-flow", "", ""]

    pane_driver.release_schedule("w1:p1")
    monkeypatch.delenv("CODEX_THREAD_ID")
    pane.kind, pane.real = "agy", "conv-agy-1"
    pane.pid = fake._new_pid()
    assert hr.schedule("agy-thread") == "w1:p1"
    assert in_pane[-1][-5:] == ["w1:p1", "conv-agy-1", "agy-thread", "", ""]


def test_without_a_handoff_left_nothing_is_started(
    fake: pane_fake.FakeHerdr, in_pane: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import handoff

    fake.add("w1:p1", kind="claude", status="working", real="s1", session="s1")
    monkeypatch.setattr(handoff, "own_threads", list)
    with pytest.raises(hr.RestartError, match="沒有待接"):
        hr.schedule()
    assert in_pane == []


def test_a_named_thread_is_picked_up_by_name(fake: pane_fake.FakeHerdr, in_pane: list, waiting) -> None:
    fake.add("w1:p1", kind="claude", status="working", real="s1", session="s1")

    assert hr.schedule("GUI 改版") == "w1:p1"
    assert in_pane[0][-5:] == ["w1:p1", "s1", "GUI 改版", "", ""]


def test_another_conversation_in_the_pane_is_not_cleared(fake: pane_fake.FakeHerdr, waiting) -> None:
    # 等的時候使用者 /exit 又 resume 了別段對話
    fake.add("w1:p1", kind="claude", real="other", session="other")
    with pytest.raises(hr.RestartError, match="不是寫交接的那段"):
        hr.restart("w1:p1", "s1", "")
    assert fake.typed == []


def test_a_draft_typed_after_clearing_stops_the_pickup(fake: pane_fake.FakeHerdr, waiting) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")

    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line == "/clear":
            pane_fake.default_submit(fake, pane, line)
            pane.draft = "I was typing"
            return True
        return False

    fake.on_submit = submit
    with pytest.raises(hr.RestartError, match="草稿"):
        hr.restart("w1:p1", "s1", "")
    assert fake.typed_lines() == ["/clear"]


def test_a_failed_read_is_not_taken_for_a_new_conversation(fake: pane_fake.FakeHerdr, waiting) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")

    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line == "/clear":
            fake.queries_down = True
            return True
        return False

    fake.on_submit = submit
    with pytest.raises(hr.RestartError, match="沒有換新"):
        hr.restart("w1:p1", "s1", "")
    assert fake.typed_lines() == ["/clear"]


def _missing(name: str):
    raise ValueError("沒有這則交接")


def test_a_named_thread_that_is_not_waiting_is_refused(
    fake: pane_fake.FakeHerdr, in_pane: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import handoff

    fake.add("w1:p1", kind="claude", status="working", real="s1", session="s1")
    monkeypatch.setattr(handoff, "_load_or_fail", _missing)
    with pytest.raises(hr.RestartError, match="沒有清空"):
        hr.schedule("no-such-thread")
    assert in_pane == []


def test_a_frozen_build_gives_the_child_its_own_bundle(
    fake: pane_fake.FakeHerdr, waiting, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    fake.add("w1:p1", kind="claude", status="working", real="s1", session="s1")
    monkeypatch.setattr(pane_driver.sys, "frozen", True, raising=False)
    seen: list = []
    monkeypatch.setattr(subprocess, "Popen", lambda command, **kwargs: seen.append(kwargs["env"]))
    hr.schedule("t")
    assert seen[0]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_a_pane_takes_one_restart_at_a_time(fake: pane_fake.FakeHerdr, in_pane: list, waiting) -> None:
    fake.add("w1:p1", kind="claude", status="working", real="s1", session="s1")
    hr.schedule("t")
    with pytest.raises(hr.RestartError, match="已經排了一次"):
        hr.schedule("t")
    assert len(in_pane) == 1


def test_a_thread_taken_while_waiting_is_not_cleared(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")

    def taken(thread: str, author: str = "") -> None:
        raise hr.RestartError("已經結案或被接走了")

    monkeypatch.setattr(hr, "_require_pending", taken)
    with pytest.raises(hr.RestartError, match="被接走"):
        hr.restart("w1:p1", "s1", "t")
    assert fake.typed == []


def test_a_thread_name_must_match_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import handoff

    other = type("Note", (), {"thread": "api/v2", "state": handoff.OPEN})()
    monkeypatch.setattr(handoff, "_load_or_fail", lambda name: other)
    with pytest.raises(hr.RestartError, match="另一條線"):
        hr._require_pending("api-v2")


def test_the_detached_half_runs_a_valid_request_and_frees_the_pane(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list = []
    monkeypatch.setattr(hr, "restart", lambda *a: ran.append(a))
    pane_driver.claim_schedule("w1:p1")
    assert hr.run_detached(["w1:p1", "s1", ""]) == 0
    assert ran == [("w1:p1", "s1", "", hr.KEEP)]
    assert not pane_driver._schedule_path("w1:p1").exists()


def test_a_pane_that_started_working_again_gets_nothing_typed(fake: pane_fake.FakeHerdr, waiting) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")

    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line == "/clear":
            pane_fake.default_submit(fake, pane, line)
            pane.status = "working"
            return True
        return False

    fake.on_submit = submit
    with pytest.raises(hr.RestartError, match="還沒停下"):
        hr.restart("w1:p1", "s1", "")
    assert fake.typed_lines() == ["/clear"]


def test_a_failed_detached_restart_is_logged_and_shown(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import shared_hooks

    def boom(*args):
        raise hr.RestartError("輸入框有字")

    logged: list = []
    monkeypatch.setattr(hr, "restart", boom)
    monkeypatch.setattr(shared_hooks, "_log", lambda name, message: logged.append((name, message)))
    assert hr.run_detached(["w1:p1", "s1", ""]) == 1
    assert logged == [(hr.COMMAND, "輸入框有字")]
    assert [pane_fake.BINARY, "notification", "show", "acg", "--body", "輸入框有字"] in fake.argv


def test_an_unexpected_error_in_the_detached_half_is_reported_too(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import shared_hooks

    def boom(*args):
        raise PermissionError("sessions/123.json")

    logged: list = []
    monkeypatch.setattr(hr, "restart", boom)
    monkeypatch.setattr(shared_hooks, "_log", lambda name, message: logged.append(message))
    pane_driver.claim_schedule("w1:p1")
    assert hr.run_detached(["w1:p1", "s1", ""]) == 1
    assert len(logged) == 1
    assert "w1:p1" in logged[0]
    assert "PermissionError: sessions/123.json" in logged[0]
    assert any(argv[1:3] == ["notification", "show"] for argv in fake.argv)
    assert not pane_driver._schedule_path("w1:p1").exists()


@pytest.mark.parametrize("flag", ["--help", "-h"])
@pytest.mark.parametrize("action", ["list", "write", "restart", "name", "claim", "done"])
def test_asking_a_handoff_subcommand_for_help_never_runs_it(
    action: str, flag: str, fake: pane_fake.FakeHerdr, in_pane: list,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    # 2026-12-22:`restart --help` 去找叫 --help 的線,`name --help` 真的排了改名
    from ai_config import handoff
    from ai_config.commands import memory_handoff

    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    for name in ("write", "claim", "done", "_load_or_fail"):
        monkeypatch.setattr(handoff, name, lambda *a, **k: pytest.fail("ran the subcommand"))
    assert memory_handoff._handoff([action, flag]) == 0
    assert "Usage:" in "".join(capsys.readouterr())
    assert in_pane == []


def test_a_handoff_body_may_mention_help(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import handoff
    from ai_config.commands import memory_handoff

    class Written(Exception):
        pass

    def write(thread, body, force=False):
        assert (thread, body) == ("線", "--help 要印用法")
        raise Written

    monkeypatch.setattr(handoff, "write", write)
    with pytest.raises(Written):
        memory_handoff._handoff(["write", "線", "--help", "要印用法"])


def test_a_session_name_cannot_look_like_an_option() -> None:
    from ai_config import session_naming

    assert session_naming.valid("--help") == ""
    assert session_naming.valid("-x") == ""
    assert session_naming.valid("acg-1") == "acg-1"


HANDED_OVER = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
IN_BACKGROUND = "22222222-2222-4222-8222-222222222222"


def _transcript(home, session: str, *types: str) -> None:
    folder = home / "projects" / "-work"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session}.jsonl").write_text(
        "".join(json.dumps({"type": kind}) + "\n" for kind in types), encoding="utf-8",
    )


def _record(home, pid: int, **fields: object) -> None:
    folder = home / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{pid}.json").write_text(json.dumps(fields), encoding="utf-8")


WORKER = 900001


@pytest.fixture
def background_pane(
    fake: pane_fake.FakeHerdr, waiting, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> pane_fake.Pane:
    """Seen on Windows 2026-12-22: the pane's process only displays a background session."""
    home = tmp_path / "claude"
    monkeypatch.setattr(paths, "CLAUDE_HOME", home)
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(pane_agents, "claude_session_record", READ_RECORD)
    monkeypatch.setattr(
        processes, "pid_alive",
        lambda pid: pid not in fake.dead if pid == WORKER else fake.alive(pid),
    )
    _transcript(home, HANDED_OVER, "user", "assistant", "continued-in", "cost-state")
    pane = fake.add("w2:p2", kind="claude", real=IN_BACKGROUND, session=IN_BACKGROUND)
    _record(home, pane.pid, kind="interactive", sessionId=HANDED_OVER)
    _record(home, WORKER, kind="bg", sessionId=IN_BACKGROUND)

    def submit(target: pane_fake.Pane, line: str) -> bool:
        pane_fake.default_submit(fake, target, line)
        _record(home, WORKER, kind="bg", sessionId=target.real)
        return True

    fake.on_submit = submit
    return pane


def _seen(fake: pane_fake.FakeHerdr, pane: pane_fake.Pane) -> str:
    return hr._session(fake._agent_record(pane), pane.id)


def test_a_pane_showing_a_background_session_is_cleared_and_picked_up(
    fake: pane_fake.FakeHerdr, background_pane: pane_fake.Pane,
) -> None:
    assert _seen(fake, background_pane) == IN_BACKGROUND
    hr.restart("w2:p2", IN_BACKGROUND, "")
    assert fake.typed_lines() == ["/clear", "/acg:pickup"]


@pytest.mark.parametrize("reported", [HANDED_OVER, HANDED_OVER.upper(), ""])
def test_a_background_pane_herdr_cannot_place_counts_as_unread(
    reported: str, fake: pane_fake.FakeHerdr, background_pane: pane_fake.Pane,
) -> None:
    background_pane.session = reported
    assert _seen(fake, background_pane) == ""


def test_a_background_pane_that_moved_on_behind_herdr_is_not_cleared(
    fake: pane_fake.FakeHerdr, background_pane: pane_fake.Pane, tmp_path,
) -> None:
    # herdr 還報排程時那段,背景 session 其實已經換到別段:不能清掉別段
    background_pane.real = OLD
    _record(tmp_path / "claude", WORKER, kind="bg", sessionId=OLD)
    with pytest.raises(hr.RestartError, match="沒有清空"):
        hr.restart("w2:p2", IN_BACKGROUND, "")
    assert fake.typed_lines() == []


def test_a_dead_background_session_does_not_vouch_for_herdr(
    fake: pane_fake.FakeHerdr, background_pane: pane_fake.Pane,
) -> None:
    fake.dead.add(WORKER)
    assert _seen(fake, background_pane) == ""


def test_falling_back_to_the_handed_over_id_is_not_a_new_conversation(
    fake: pane_fake.FakeHerdr, background_pane: pane_fake.Pane, tmp_path,
) -> None:
    def submit(target: pane_fake.Pane, line: str) -> bool:
        _transcript(tmp_path / "claude", HANDED_OVER)   # /clear 沒生效,標記又剛好讀不到
        return True

    fake.on_submit = submit
    with pytest.raises(hr.RestartError, match="沒有換新"):
        hr.restart("w2:p2", IN_BACKGROUND, "")
    assert fake.typed_lines() == ["/clear"]


def test_a_conversation_resumed_after_going_to_the_background_is_itself_again(
    fake: pane_fake.FakeHerdr, background_pane: pane_fake.Pane, tmp_path,
) -> None:
    _transcript(tmp_path / "claude", HANDED_OVER, "continued-in", "user", "assistant", "cost-state")
    assert _seen(fake, background_pane) == HANDED_OVER


def test_the_background_marker_is_found_behind_long_or_broken_lines(
    background_pane: pane_fake.Pane, tmp_path,
) -> None:
    path = tmp_path / "claude" / "projects" / "-work" / f"{HANDED_OVER}.jsonl"
    long_line = json.dumps({"type": "cost-state", "x": "x" * 300_000})
    path.write_text(
        '{"type": "user"}\n{"type": "continued-in"}\n' + long_line + "\n" + "[" * 5000 + '\n{"type": "us',
        encoding="utf-8",
    )
    assert transcripts.continued_elsewhere(HANDED_OVER) is True


def test_a_malformed_session_id_is_not_an_identity(
    fake: pane_fake.FakeHerdr, background_pane: pane_fake.Pane, tmp_path,
) -> None:
    _record(tmp_path / "claude", background_pane.pid, sessionId=[1])
    background_pane.session = ""
    assert _seen(fake, background_pane) == ""


def test_plugins_are_not_reloaded_in_a_conversation_nobody_can_name(
    fake: pane_fake.FakeHerdr, background_pane: pane_fake.Pane,
) -> None:
    from ai_config import agents_restart

    background_pane.session = HANDED_OVER
    outcome = agents_restart._reload_claude_pane("w2:p2")
    assert outcome.status == "skipped"
    assert "哪一段對話" in outcome.detail
    assert fake.typed_lines() == []


def test_a_background_pane_is_never_relaunched(
    background_pane: pane_fake.Pane, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: True)
    monkeypatch.setattr(pane_agents, "pane_stale", lambda *a, **k: True)
    assert hr._relaunch_name(pane_agents.CLAUDE, background_pane.pid, "") is None
    assert hr._relaunch_name(pane_agents.CLAUDE, background_pane.pid, "一條線") is None


@pytest.fixture
def left_thread(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from ai_config import handoff

    note = SimpleNamespace(
        project="P", thread="一條線", state=handoff.OPEN, updated="2026-12-22T01:00:00Z",
    )
    monkeypatch.setattr(handoff, "own_threads", lambda: [note])
    monkeypatch.setattr(handoff, "load_all", lambda project="": [note])
    return note


@pytest.fixture
def wall(monkeypatch: pytest.MonkeyPatch) -> list:
    now = [1_000_000.0]
    monkeypatch.setattr(hr.time, "time", lambda: now[0])
    return now


def _announced(capsys: pytest.CaptureFixture, event: str = "SessionStart") -> str:
    from ai_config import memory_hooks

    capsys.readouterr()
    memory_hooks._announce_missed_pickups({"hook_event_name": event})
    return capsys.readouterr().out


def _owed_files() -> list:
    return sorted(hr._owed_dir().glob("*"))


def test_a_cleared_pane_without_a_pickup_is_announced_until_the_thread_is_taken(
    fake: pane_fake.FakeHerdr, waiting, left_thread, capsys: pytest.CaptureFixture,
) -> None:
    from ai_config import handoff

    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    fake.on_submit = lambda pane, line: line == "/clear"
    assert hr.run_detached(["w1:p1", "s1", ""]) == 1

    assert _announced(capsys, "UserPromptSubmit") == ""
    for _ in range(2):
        out = _announced(capsys)
        assert "w1:p1" in out
        assert "一條線" in out
        assert "對話沒有換新" in out

    left_thread.state = handoff.DONE
    assert _announced(capsys) == ""
    assert _owed_files() == []


def test_a_detached_half_killed_right_after_the_clear_is_announced_once_overdue(
    fake: pane_fake.FakeHerdr, waiting, left_thread, wall: list,
) -> None:
    def submit(pane: pane_fake.Pane, line: str) -> bool:
        pane_fake.default_submit(fake, pane, line)
        raise SystemExit   # 行程在這裡被結束

    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    fake.on_submit = submit
    with pytest.raises(SystemExit):
        hr.restart("w1:p1", "s1", "")

    assert hr.missed_pickups() == []
    wall[0] += hr.OWED_GRACE + 1
    assert hr.missed_pickups() == [("w1:p1", [left_thread.thread], "背景程序沒做完就結束了")]


def test_a_typed_pickup_settles_only_when_the_thread_is_claimed(
    fake: pane_fake.FakeHerdr, waiting, left_thread, wall: list,
) -> None:
    from ai_config import handoff

    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    hr.restart("w1:p1", "s1", "")
    assert hr.missed_pickups() == []
    wall[0] += hr.OWED_GRACE + 1
    assert hr.missed_pickups() == [("w1:p1", [left_thread.thread], "已送出接手指令,但沒有接走")]
    left_thread.state = handoff.DONE
    assert hr.missed_pickups() == []
    assert _owed_files() == []


def test_a_same_named_handoff_written_later_is_not_the_missed_one(
    fake: pane_fake.FakeHerdr, waiting, left_thread, wall: list,
) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    hr.restart("w1:p1", "s1", "")
    wall[0] += hr.OWED_GRACE + 1
    left_thread.updated = "2026-12-22T09:00:00Z"
    assert hr.missed_pickups() == []


def test_a_refusal_before_typing_owes_nothing(fake: pane_fake.FakeHerdr, waiting, left_thread) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1", draft="還沒打完")
    with pytest.raises(hr.RestartError, match="草稿"):
        hr.restart("w1:p1", "s1", "")
    assert _owed_files() == []


def test_another_clear_in_the_pane_or_an_unreadable_note_keeps_the_notice(
    left_thread, wall: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import handoff

    with pytest.raises(hr.RestartError), hr._pickup_owed("w1:p1", "") as owed:
        owed.save(cleared=True)
        raise hr.RestartError("沒有換新")
    other = SimpleNamespace(project="P", thread="另一條", state=handoff.DONE, updated="x")
    monkeypatch.setattr(handoff, "own_threads", lambda: [other])
    with hr._pickup_owed("w1:p1", ""):
        pass
    expected = [("w1:p1", [left_thread.thread], "沒有換新")]
    monkeypatch.setattr(handoff, "load_all", lambda project="": [left_thread, other])
    assert hr.missed_pickups() == expected
    monkeypatch.setattr(handoff, "load_all", lambda project="": [])
    assert hr.missed_pickups() == []
    monkeypatch.setattr(handoff, "load_all", lambda project="": [left_thread])
    assert hr.missed_pickups() == expected


def test_panes_clearing_at_the_same_time_keep_their_own_records(left_thread) -> None:
    with (
        pytest.raises(hr.RestartError),
        hr._pickup_owed("w1:p1", "") as first, hr._pickup_owed("w1:p2", "") as second,
    ):
        first.save(cleared=True)
        second.save(cleared=True)
        raise hr.RestartError("沒有換新")
    assert [pane for pane, *_ in hr.missed_pickups()] == ["w1:p1", "w1:p2"]


@pytest.mark.parametrize("content", [
    "", "[]", "[" * 5000, '{"pane": "w1:p1", "at": 1, "threads": 1}',
    '{"pane": "w1:p1", "at": 1, "threads": [[{}, "t", "u"]]}', '{"pane": 1, "at": 1, "threads": []}',
])
def test_a_damaged_record_never_stops_the_session_start_hook(
    content: str, left_thread, capsys: pytest.CaptureFixture,
) -> None:
    hr._owed_dir().mkdir(parents=True)
    (hr._owed_dir() / "1-w1_p1.json").write_text(content, encoding="utf-8")
    assert _announced(capsys) == ""
    assert _owed_files() == []


def test_an_unwritable_record_never_hides_the_real_error(
    left_thread, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hr.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError("busy")))
    with pytest.raises(hr.RestartError, match="orig"), hr._pickup_owed("w1:p1", "") as owed:
        owed.save(cleared=True)
        raise hr.RestartError("orig \ud800")


def test_a_notification_herdr_refuses_leaves_a_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import shared_hooks

    logged: list = []
    monkeypatch.setattr(shared_hooks, "_log", lambda name, message: logged.append((name, message)))
    monkeypatch.setattr(pane_driver, "run", lambda *a, **k: (2, "", "unrecognized subcommand"))
    pane_driver.notify("x")
    assert logged == [("herdr-notification", "通知沒有送出:unrecognized subcommand")]


def test_a_missing_herdr_does_not_break_the_failure_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pane_driver, "run", lambda *a, **k: (-1, "", "herdr not found"))
    hr.report_failure(hr.COMMAND, "x")


def _status_keys(fake: pane_fake.FakeHerdr, key: str) -> int:
    return sum(1 for _pane, pressed in fake.keys if pressed == key)


def test_codex_restart_probes_status_and_sends_new_and_claim_text(
    fake: pane_fake.FakeHerdr, waiting,
) -> None:
    fake.add("w1:p2", kind="codex", real=OLD)

    hr.restart("w1:p2", OLD, "codex-thread")

    assert fake.typed_lines("w1:p2") == [
        "/status", "/new", "/status", pane_agents.CODEX.pickup_text("codex-thread"),
    ]
    assert _status_keys(fake, "Right") == 4
    assert _status_keys(fake, "Esc") == 2


_PICKER = (
    "  Where should the new conversation run?\n\n"
    "› 1. Use current Git worktree  Keep using the current working directory\n"
    "  2. Create new Git worktree   Create a separate checkout\n\n"
    "  enter select · esc back\n"
)


def test_codex_restart_confirms_worktree_picker_on_current_worktree(
    fake: pane_fake.FakeHerdr, waiting,
) -> None:
    fake.add("w1:p2", kind="codex", status="done", real=OLD)
    confirmed: list = []

    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line == "/new":
            pane.screen_override = lambda _p: _PICKER
            return True
        if line == "" and pane.screen_override is not None:
            pane.screen_override = None
            pane.real = pane_fake.next_id(pane.real)
            confirmed.append(True)
            return True
        return False

    fake.on_submit = submit
    hr.restart("w1:p2", OLD, "codex-worktree")

    assert confirmed == [True]
    assert [line for line in fake.typed_lines("w1:p2") if line] == [
        "/status", "/new", "/status", pane_agents.CODEX.pickup_text("codex-worktree"),
    ]


def test_codex_confirm_new_refuses_when_create_new_worktree_is_selected(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p2", kind="codex", real=OLD)
    pane.screen_override = lambda _p: (
        "  Where should the new conversation run?\n"
        "  1. Use current Git worktree\n"
        "› 2. Create new Git worktree\n"
    )
    with pytest.raises(hr.RestartError, match="沒停在目前 worktree"):
        pane_driver.confirm_codex_new_picker("w1:p2", pane.pid)
    assert fake.keys == []


def test_codex_schedule_resolves_real_pane_from_codex_thread_id(
    fake: pane_fake.FakeHerdr, in_pane: list, waiting, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w4:p4")
    monkeypatch.setenv("CODEX_THREAD_ID", OLD)
    fake.add("w1:p1G", kind="codex", status="working", real=OLD)
    monkeypatch.setattr(pane_agents, "resolve_codex_pane", lambda thread, fallback_pane="": "w1:p1G")

    assert hr.schedule("e2e-thread") == "w1:p1G"
    assert in_pane[-1][-5:] == ["w1:p1G", OLD, "e2e-thread", "", ""]

    # 分不出是哪一格時拒絕,不去清 fallback 那一格
    pane_driver.release_schedule("w1:p1G")
    monkeypatch.setattr(pane_agents, "resolve_codex_pane", lambda thread, fallback_pane="": "")
    with pytest.raises(hr.RestartError, match="無法確認目前 Codex 對話"):
        hr.schedule("e2e-thread")


def test_codex_restart_with_explicit_thread_id_verifies_status_before_new(
    fake: pane_fake.FakeHerdr, waiting,
) -> None:
    fake.add("w1:p1G", kind="codex", status="done", real="019a0000-0000-7000-8000-000000000099")

    with pytest.raises(hr.RestartError, match="不是寫交接的那段"):
        hr.restart("w1:p1G", OLD, "e2e-thread")
    assert fake.typed_lines() == ["/status"]


def test_agy_restart_uses_live_presence_lock_even_when_herdr_agent_session_stays_stale(
    fake: pane_fake.FakeHerdr, waiting,
) -> None:
    stale = "conv-old-stale"
    fake.add("w1:p1H", kind="agy", status="done", real=stale, session=stale)

    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line == "/clear":
            pane.real = "conv-new-live"   # herdr:antigravity_cli 的值留在舊的
            return True
        return False

    fake.on_submit = submit
    hr.restart("w1:p1H", stale, "agy-thread")

    assert fake.typed_lines() == ["/clear", pane_agents.AGY.pickup_text("agy-thread")]


def test_codex_new_picker_is_recognised_when_a_narrow_pane_wraps_it(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p2", kind="codex", real=OLD)
    pane.screen_override = lambda _p: (
        "  Where should the new\n  conversation run?\n"
        "› 1. Use current Git\n     worktree\n  2. Create new Git worktree\n  enter select · esc back\n"
    )
    assert pane_driver.confirm_codex_new_picker("w1:p2", pane.pid) is True
    assert fake.keys == [("w1:p2", "Enter")]


def test_the_detached_half_waits_out_background_work_before_relaunching(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tries: list = []

    def busy_twice(*args):
        tries.append(fake.clock.now)
        if len(tries) <= 2:
            raise pane_driver.BackgroundWorkRunning("還有背景工作,已按 Esc 取消")

    monkeypatch.setattr(hr, "restart", busy_twice)
    pane_driver.claim_schedule("w1:p1")

    assert hr.run_detached(["w1:p1", "s1", ""]) == 0
    assert len(tries) == 3 and tries[1] - tries[0] >= 60
    assert not pane_driver._schedule_path("w1:p1").exists()


def test_the_detached_half_gives_up_on_background_work_that_never_ends(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import agents_restart, shared_hooks

    tries: list = []

    def always_busy(*args):
        tries.append(fake.clock.now)
        raise pane_driver.BackgroundWorkRunning("還有背景工作,已按 Esc 取消")

    logged: list = []
    monkeypatch.setattr(hr, "restart", always_busy)
    monkeypatch.setattr(shared_hooks, "_log", lambda name, message: logged.append(message))

    assert hr.run_detached(["w1:p1", "s1", ""]) == 1
    assert tries[-1] - tries[0] <= agents_restart.BACKGROUND_WAIT_LIMIT
    assert logged and "背景工作還沒做完" in logged[0] and "窗格維持原狀" in logged[0]


def test_agy_presence_is_readable_without_proc_only_when_the_os_names_a_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind, **_kw: 4242)

    monkeypatch.setattr(pane_agents, "agy_presence_session", lambda pid, **_kw: "conv-live")
    assert hr._presence_readable("w1:p3", pane_agents.AGY) is True

    monkeypatch.setattr(pane_agents, "agy_presence_session", lambda pid, **_kw: "")
    assert hr._presence_readable("w1:p3", pane_agents.AGY) is False

    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind, **_kw: None)
    assert hr._presence_readable("w1:p3", pane_agents.AGY) is False


def test_agy_presence_is_readable_with_proc_without_asking_the_os(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: True)

    assert hr._presence_readable("w1:p3", pane_agents.AGY) is True


# ─── model and effort between the clear and the pickup ────────

OPUS = hr.Setup("claude-opus-5-6", "high")


class Claude:
    """Claude's transcripts as 2.1.355 writes them (checked in a real pane, 2026-12-22)."""

    def __init__(self, fake: pane_fake.FakeHerdr, home) -> None:
        self.fake, self.home = fake, home
        self.answers = {
            "/model": lambda value: f"Set model to `{value}` and saved as your default for new sessions",
            "/effort": lambda value: f"Set effort level to {value} (saved as your default for new sessions): x",
        }
        fake.on_submit = self.submit

    def write(self, session: str, *records: dict) -> None:
        folder = self.home / "projects" / "-work"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / f"{session}.jsonl").open("a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(record, ensure_ascii=False) + "\n" for record in records)

    def prompt(self, session: str, text: str, at: str) -> None:
        self.write(session, {"type": "user", "timestamp": at, "message": {"role": "user", "content": text}})

    def submit(self, pane: pane_fake.Pane, line: str) -> bool:
        command, _, value = line.partition(" ")
        if command not in self.answers:
            return False
        name = f"<command-name>{command}</command-name>\n<command-args>{value}</command-args>"
        self.write(pane.real, {"type": "user", "message": {"role": "user", "content": name}})
        answer = self.answers[command](value)
        if answer is not None:
            out = f"<local-command-stdout>{answer}</local-command-stdout>"
            # 被拒絕的 /model 是 system 紀錄,其他是 user
            self.write(pane.real, {"type": "system", "subtype": "local_command", "content": out}
                       if "not found" in answer else {"type": "user", "message": {"content": out}})
        return True


@pytest.fixture
def claude(fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch, tmp_path) -> Claude:
    monkeypatch.setattr(paths, "CLAUDE_HOME", tmp_path / "claude")
    return Claude(fake, tmp_path / "claude")


def test_model_then_effort_are_set_in_the_empty_conversation_before_the_pickup(
    fake: pane_fake.FakeHerdr, waiting, claude: Claude,
) -> None:
    fake.add("w1:p1", kind="claude", real=OLD, session=OLD)
    hr.restart("w1:p1", OLD, "", OPUS)
    assert fake.typed_lines() == ["/clear", "/model claude-opus-5-6", "/effort high", "/acg:pickup"]


def test_only_what_was_asked_for_is_switched(fake: pane_fake.FakeHerdr, waiting, claude: Claude) -> None:
    fake.add("w1:p1", kind="claude", real=OLD, session=OLD)
    hr.restart("w1:p1", OLD, "一條線", hr.Setup(effort="xhigh"))
    assert fake.typed_lines() == ["/clear", "/effort xhigh", "/acg:pickup '一條線'"]


@pytest.mark.parametrize(("command", "answer", "typed"), [
    ("/model", "Model 'claude-opus-5-6' not found", ["/clear", "/model claude-opus-5-6"]),
    ("/effort", "Unknown option: high. Options: low, medium", ["/clear", "/model claude-opus-5-6", "/effort high"]),
    # 名稱相近的等級不能當成設好了
    ("/effort", "Set effort level to highest (x)", ["/clear", "/model claude-opus-5-6", "/effort high"]),
    ("/model", None, ["/clear", "/model claude-opus-5-6"]),
])
def test_a_setting_that_did_not_take_stops_before_the_pickup(
    fake: pane_fake.FakeHerdr, waiting, claude: Claude, left_thread, command: str, answer, typed: list,
) -> None:
    claude.answers[command] = lambda value: answer
    fake.add("w1:p1", kind="claude", real=OLD, session=OLD)
    with pytest.raises(hr.RestartError, match="已清空但沒有接手") as raised:
        hr.restart("w1:p1", OLD, "", OPUS)
    assert (answer or "沒有結果") in str(raised.value)
    assert fake.typed_lines() == typed
    # 就算通知沒人看到,下次開 session 也會提醒
    [(pane, threads, reason)] = hr.missed_pickups()
    assert (pane, threads) == ("w1:p1", [left_thread.thread])
    assert "沒有接手" in reason


@pytest.mark.parametrize("args", [
    ["--model"], ["--model", "--effort", "high"], ["--model="], ["--effort", "turbo"],
    ["--model", "opus; rm -rf"], ["--model", "a\nb"], ["--model", "/clear"],
    ["--model", "a", "--model", "b"],
])
def test_settings_that_cannot_be_typed_are_refused_before_anything_is_cleared(args: list) -> None:
    with pytest.raises(hr.RestartError):
        hr.take_setup(args)


def test_settings_are_told_apart_from_the_thread() -> None:
    assert hr.take_setup(["線", "--model", "claude-opus-5-6[1m]", "--effort=max"]) == (
        ["線"], hr.Setup("claude-opus-5-6[1m]", "max"),
    )
    assert hr.take_setup(["線"]) == (["線"], hr.KEEP)
    assert not hr.KEEP


def test_scheduling_carries_the_settings_to_the_background_job(
    fake: pane_fake.FakeHerdr, in_pane: list, waiting, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    from ai_config.commands import memory_handoff

    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    assert memory_handoff._handoff(["restart", "線", "--model", "claude-opus-5-6", "--effort", "high"]) == 0
    assert in_pane[0][-5:] == ["w1:p1", "s1", "線", "claude-opus-5-6", "high"]
    assert "模型 claude-opus-5-6、effort high" in capsys.readouterr().out
    ran: list = []
    monkeypatch.setattr(hr, "restart", lambda *a: ran.append(a))
    assert hr.run_detached(in_pane[0][-5:]) == 0
    assert ran == [("w1:p1", "s1", "線", OPUS)]

    assert memory_handoff._handoff(["restart", "線", "--modle", "x"]) == 1
    assert len(in_pane) == 1


def test_settings_are_refused_for_a_pane_that_is_not_claude(
    fake: pane_fake.FakeHerdr, in_pane: list, waiting,
) -> None:
    fake.add("w1:p1", kind="agy", real="c1", session="c1")
    with pytest.raises(hr.RestartError, match="只支援 Claude"):
        hr.schedule("線", OPUS)
    assert in_pane == []


# ─── several panes at once ────────────────────────────────────

A, B = "019a0000-0000-7000-8000-00000000000a", "019a0000-0000-7000-8000-00000000000b"
BEFORE, WRITTEN, AFTER = "2026-12-22T01:00:00Z", "2026-12-22T01:05:00Z", "2026-12-22T01:05:09Z"


def _note(author: str, thread: str, **changes: str) -> SimpleNamespace:
    from ai_config import handoff

    fields = {"project": "P", "state": handoff.OPEN, "updated": WRITTEN, "session_name": "lead"}
    return SimpleNamespace(author=author, thread=thread, **{**fields, **changes})


@pytest.fixture
def notes(fake: pane_fake.FakeHerdr, claude: Claude, monkeypatch: pytest.MonkeyPatch) -> list:
    from ai_config import handoff

    kept = [_note(A, "甲線"), _note(B, "乙線")]
    monkeypatch.setattr(handoff, "load_all", lambda project="": list(kept))
    monkeypatch.setattr(handoff, "_load_or_fail", lambda name: next(n for n in kept if n.thread == name))
    for pane, session in (("w1:p2", A), ("w1:p3", B)):
        fake.add(pane, kind="claude", real=session, session=session)
        claude.prompt(session, "請交接", BEFORE)
    return kept


def _lines(fake: pane_fake.FakeHerdr, pane: str) -> list[str]:
    return [text for where, text in fake.typed if where == pane]


def test_several_panes_are_cleared_switched_and_picked_up(fake: pane_fake.FakeHerdr, notes: list) -> None:
    outcomes = list(hr.restart_others(["w1:p2", "w1:p3", "w1:p2"], OPUS))
    assert [(o.pane, o.status) for o in outcomes] == [("w1:p2", "restarted"), ("w1:p3", "restarted")]
    for pane, thread in (("w1:p2", "甲線"), ("w1:p3", "乙線")):
        assert _lines(fake, pane) == [
            "/clear", "/model claude-opus-5-6", "/effort high", f"/acg:pickup '{thread}'",
        ]
        assert not pane_driver._schedule_path(pane).exists()


def test_a_dry_run_types_nothing(fake: pane_fake.FakeHerdr, notes: list) -> None:
    [outcome] = list(hr.restart_others(["w1:p2"], OPUS, dry_run=True))
    assert outcome.status == "dry_run"
    assert "甲線" in outcome.detail
    assert "claude-opus-5-6" in outcome.detail
    assert fake.typed == []


@pytest.mark.parametrize(("case", "reason"), [
    ("busy", "正在忙"), ("draft", "輸入框有草稿「打到一半」"), ("no handoff", "沒有寫交接"),
    ("claimed", "沒有寫交接"), ("newer words", "還有新的進度"), ("no transcript", "讀不到時間或對話紀錄"),
    ("bad time", "讀不到時間或對話紀錄"), ("no zone", "讀不到時間或對話紀錄"),
    ("background", "背景工作"), ("codex", "只支援 Claude"), ("self", "目前所在的窗格"),
    ("scheduled", "已經排了一次"), ("gone", "沒有 agent"),
])
def test_a_pane_that_is_not_ready_is_skipped_and_the_rest_go_on(
    fake: pane_fake.FakeHerdr, notes: list, claude: Claude, monkeypatch: pytest.MonkeyPatch,
    case: str, reason: str,
) -> None:
    from ai_config import handoff

    pane = fake.panes["w1:p2"]
    if case == "busy":
        pane.status = "working"
    elif case == "draft":
        pane.draft = "打到一半"
    elif case == "no handoff":
        del notes[0]
    elif case == "claimed":
        notes[0].state = handoff.DONE
    elif case == "newer words":
        claude.prompt(A, "對了,再加一項", AFTER)
    elif case == "no transcript":
        (claude.home / "projects" / "-work" / f"{A}.jsonl").unlink()
    elif case == "bad time":
        notes[0].updated = ""
    elif case == "no zone":
        notes[0].updated = "2026-12-22T01:05:00"
    elif case == "background":
        monkeypatch.setattr(pane_driver, "background_shells_shown", lambda where: where == "w1:p2")
    elif case == "codex":
        pane.kind = "codex"
    elif case == "self":
        monkeypatch.setenv("HERDR_PANE_ID", "w1:p2")
    elif case == "scheduled":
        pane_driver.claim_schedule("w1:p2")
    elif case == "gone":
        pane.kind = None
    first, second = list(hr.restart_others(["w1:p2", "w1:p3"], hr.KEEP))
    assert first.status == "skipped"
    assert reason in first.detail
    assert _lines(fake, "w1:p2") == []
    assert second.status == "restarted"
    assert _lines(fake, "w1:p3") == ["/clear", "/acg:pickup '乙線'"]
    # 別人排的那一次不能被這裡放掉
    assert pane_driver._schedule_path("w1:p2").exists() is (case == "scheduled")


def test_a_pane_cleared_but_not_picked_up_is_a_failure_not_a_skip(
    fake: pane_fake.FakeHerdr, notes: list, claude: Claude,
) -> None:
    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line == "/clear":
            pane_fake.default_submit(fake, pane, line)
            pane.draft = "使用者馬上開始打字"
            return True
        return False

    fake.on_submit = submit
    [outcome] = list(hr.restart_others(["w1:p2"], hr.KEEP))
    assert outcome.status == "failed"
    assert "已清空但沒有接手" in outcome.detail


def _named(claude: Claude, session: str, name: str) -> None:
    _record(claude.home, 4242, sessionId=session, name=name)


def test_a_conversation_that_left_several_threads_picks_them_all_up(
    fake: pane_fake.FakeHerdr, notes: list, claude: Claude, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pane_agents, "claude_session_record", READ_RECORD)
    notes.append(_note(A, "丙線"))
    _named(claude, A, "lead")
    [outcome] = list(hr.restart_others(["w1:p2"], hr.KEEP))
    assert outcome.status == "restarted"
    assert "甲線、丙線" in outcome.detail
    assert _lines(fake, "w1:p2") == ["/clear", "/acg:pickup"]


@pytest.mark.parametrize("name", ["改過名了", ""])
def test_several_threads_are_not_picked_up_by_a_name_that_is_gone(
    fake: pane_fake.FakeHerdr, notes: list, claude: Claude, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    # 不帶線名的接手用 session 名稱認線:改過名會接不到,甚至接到別人的
    monkeypatch.setattr(pane_agents, "claude_session_record", READ_RECORD)
    notes.append(_note(A, "丙線"))
    _named(claude, A, name)
    [outcome] = list(hr.restart_others(["w1:p2"], hr.KEEP))
    assert outcome.status == "skipped"
    assert _lines(fake, "w1:p2") == []


@pytest.mark.parametrize("change", ["new turn", "still working", "claimed and rewritten"])
def test_a_pane_that_moved_on_between_the_check_and_the_clear_is_left_alone(
    fake: pane_fake.FakeHerdr, notes: list, claude: Claude, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    ready = hr._ready

    def then_changes(pane: str, *, redraw: bool) -> tuple:
        found = ready(pane, redraw=redraw)
        if change == "new turn":
            claude.prompt(A, "對了", AFTER)
        elif change == "still working":
            fake.panes[pane].status = "working"
        else:
            notes[0].author = "someone-else"
        return found

    monkeypatch.setattr(hr, "_ready", then_changes)
    started = fake.clock.now
    [outcome] = list(hr.restart_others(["w1:p2"], hr.KEEP))
    assert outcome.status == "skipped"
    assert _lines(fake, "w1:p2") == []
    assert fake.clock.now - started < 60
    assert _owed_files() == []


def test_an_unexpected_error_in_one_pane_does_not_stop_the_others(
    fake: pane_fake.FakeHerdr, notes: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = hr._ready

    def broken(pane: str, *, redraw: bool) -> tuple:
        if pane == "w1:p2":
            raise ZeroDivisionError("boom")
        return ready(pane, redraw=redraw)

    monkeypatch.setattr(hr, "_ready", broken)
    first, second = list(hr.restart_others(["w1:p2", "w1:p3"], hr.KEEP))
    assert (first.status, second.status) == ("failed", "restarted")
    assert "boom" in first.detail


def test_the_command_line_reaches_several_panes(
    fake: pane_fake.FakeHerdr, notes: list, capsys: pytest.CaptureFixture,
) -> None:
    from ai_config.commands import agents

    assert agents.run_agents(["restart", "w1:p2", "w1:p3", "--handoff", "--effort", "high", "--dry-run"]) == 0
    assert fake.typed == []
    for bad in (["--handoff"], ["w1:p2", "--handoff", "--stale"], ["w1:p2", "--handoff", "--effort", "huge"],
                ["w1:p2", "w1:p3"], ["w1:p2", "--model", "opus"],
                # 漏打 --model 的值:不能把下一個窗格當成模型,更不能清空第一格
                ["w1:p2", "--model", "--handoff", "w1:p3"], ["w1:p2", "--handoff", "--model", "w1:p3"]):
        assert agents.run_agents(["restart", *bad]) == 1
    assert fake.typed == []
    assert agents.run_agents(["restart", "w1:p2", "--handoff", "--help"]) == 0
    capsys.readouterr()


def _said(kind: str, content, **fields) -> dict:
    return {"type": kind, "timestamp": AFTER, "message": {"role": kind, "content": content}, **fields}


def _tool(command: str) -> dict:
    return _said("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": command}}])


ANSWER = _said("assistant", [{"type": "text", "text": "好了"}])
RESULT = _said("user", [{"type": "tool_result", "content": "ok"}])
LOCAL = [
    _said("user", "<local-command-caveat>x</local-command-caveat>", isMeta=True),
    _said("user", "<command-name>/model</command-name>"),
    _said("user", "<local-command-stdout>Set model to x</local-command-stdout>"),
]
# 紀錄的樣子取自真實對話(2.1.355)
SKILL = [
    _said("user", "<command-message>commit</command-message>\n<command-name>/commit</command-name>"),
    _said("user", [{"type": "text", "text": "Base directory for this skill: x"}], isMeta=True),
]


@pytest.mark.parametrize(("after", "moved"), [
    ([], False),
    ([RESULT, ANSWER], False),                                      # 寫交接那一輪的收尾
    ([_tool("acg msg send w1:p1 '寫好了'"), RESULT, ANSWER], False),
    ([_tool("acg memory handoff write '丙線' x"), RESULT, ANSWER], False),
    (LOCAL, False),
    ([_said("user", "再加一項")], True),
    ([_said("user", [{"type": "image", "source": {}}])], True),
    ([*SKILL, ANSWER], True),
    ([_said("user", "<cross-session-message>", isMeta=True, origin={"kind": "peer"})], True),
    ([_said("user", "<task-notification>", origin={"kind": "task-notification"})], True),
    ([{"type": "attachment", "timestamp": AFTER, "attachment": {"type": "queued_command", "prompt": "x"}}], True),
    ([_tool("git commit -m x"), RESULT, ANSWER], True),             # 同一輪寫完又繼續做
    ([_said("assistant", [{"type": "tool_use", "name": "Edit", "input": {}}])], True),
])
def test_what_makes_a_handoff_out_of_date(claude: Claude, after: list, moved: bool) -> None:
    moment = datetime.fromisoformat(WRITTEN)
    assert transcripts.moved_on_since(A, moment) is None
    claude.write(A, {**_said("user", "請交接"), "timestamp": BEFORE}, *after)
    assert transcripts.moved_on_since(A, moment) is moved


def test_a_conversation_that_only_ran_skills_can_be_cleared(
    fake: pane_fake.FakeHerdr, notes: list, claude: Claude,
) -> None:
    (claude.home / "projects" / "-work" / f"{A}.jsonl").unlink()
    claude.write(A, *({**record, "timestamp": BEFORE} for record in SKILL))
    # 交接的時間只到秒,同一秒內的收尾不算新進度
    claude.write(A, {**_tool("acg memory handoff write x y"), "timestamp": "2026-12-22T01:05:00.250Z"})
    [outcome] = list(hr.restart_others(["w1:p2"], hr.KEEP))
    assert outcome.status == "restarted"


def _command(value: str, *outputs: str) -> list[dict]:
    name = f"<command-name>/model</command-name>\n<command-args>{value}</command-args>"
    return [_said("user", name), *(
        {"type": "system", "content": f"<local-command-stdout>{text}</local-command-stdout>"} for text in outputs
    )]


@pytest.mark.parametrize(("records", "expected"), [
    (_command("a", "Set model to a"), [("a", "Set model to a")]),
    (_command("a", "", "Set model to a"), [("a", "Set model to a")]),
    (_command("a", "\x1b[38:5:10mSet model to a\x1b[0m"), [("a", "Set model to a")]),
    ([*_command("bad"), *_command("b", "Set model to b")], [("b", "Set model to b")]),
    # 沒有結果的指令,不能認領之後別人引用的文字
    ([*_command("bad"), _said("user", "他說 <local-command-stdout>Set model to x</local-command-stdout>")], []),
    ([*_command("bad"), ANSWER, *_command("", "Set model to x")[1:]], []),
    ([_said("user", "<command-name>/model</command-name><command-args>a</command-args>"
            "<local-command-stdout>Set model to a</local-command-stdout>")], [("a", "Set model to a")]),
])
def test_an_answer_belongs_to_the_command_right_before_it(claude: Claude, records: list, expected: list) -> None:
    claude.write(A, *records)
    assert transcripts.command_results(A, "/model") == expected


def test_settings_that_bypass_the_command_line_are_checked_too(
    fake: pane_fake.FakeHerdr, in_pane: list, waiting,
) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    with pytest.raises(hr.RestartError):
        hr.schedule("線", hr.Setup("opus\n/exit"))
    assert hr.run_detached(["w1:p1", "s1", "線", "opus\n/exit", ""]) == 1
    assert fake.typed == in_pane == []
