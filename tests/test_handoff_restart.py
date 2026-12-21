"""Clearing and picking up again after a handoff, typed in through herdr."""

import subprocess

import pane_fake
import pytest

from ai_config import handoff_restart as hr
from ai_config import pane_agents, pane_driver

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
    monkeypatch.setattr(hr, "_require_pending", lambda thread: None)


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
    monkeypatch.setattr(hr, "restart", lambda pane, session, thread: pytest.fail("ran"))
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
    assert in_pane[-1][-3:] == ["w1:p1", OLD, "fix-flow"]

    pane_driver.release_schedule("w1:p1")
    monkeypatch.delenv("CODEX_THREAD_ID")
    pane.kind, pane.real = "agy", "conv-agy-1"
    pane.pid = fake._new_pid()
    assert hr.schedule("agy-thread") == "w1:p1"
    assert in_pane[-1][-3:] == ["w1:p1", "conv-agy-1", "agy-thread"]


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
    assert in_pane[0][-3:] == ["w1:p1", "s1", "GUI 改版"]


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

    def taken(thread: str) -> None:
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
    monkeypatch.setattr(hr, "restart", lambda pane, session, thread: ran.append((pane, session, thread)))
    pane_driver.claim_schedule("w1:p1")
    assert hr.run_detached(["w1:p1", "s1", ""]) == 0
    assert ran == [("w1:p1", "s1", "")]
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

    def boom(pane, session, thread):
        raise hr.RestartError("輸入框有字")

    logged: list = []
    monkeypatch.setattr(hr, "restart", boom)
    monkeypatch.setattr(shared_hooks, "_log", lambda name, message: logged.append((name, message)))
    assert hr.run_detached(["w1:p1", "s1", ""]) == 1
    assert logged == [(hr.COMMAND, "輸入框有字")]
    assert [pane_fake.BINARY, "notification", "show", "acg", "--body", "輸入框有字"] in fake.argv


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
    assert in_pane[-1][-3:] == ["w1:p1G", OLD, "e2e-thread"]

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

    def busy_twice(pane, session, thread):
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

    def always_busy(pane, session, thread):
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
