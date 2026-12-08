"""Clearing and picking up again after a handoff, typed in through herdr."""

import pytest

from ai_config import handoff_restart as hr
from ai_config import messaging


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from ai_config import autoupdate

    monkeypatch.setattr(hr, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(hr.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(autoupdate, "state_dir", lambda: tmp_path)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)


@pytest.fixture
def waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "_require_pending", lambda thread: None)


def _agent(status: str, session: str = "s1", kind: str = "claude") -> dict:
    return {"agent": kind, "agent_status": status,
            "agent_session": {"kind": "id", "value": session}}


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


def _pane(monkeypatch: pytest.MonkeyPatch, states: list, screen: "str | list" = "❯\n") -> list:
    typed: list = []
    seq = iter(states)
    last = {"agent": states[-1]}
    screens = iter(screen) if isinstance(screen, list) else None

    def agent(pane: str) -> dict:
        last["agent"] = next(seq, last["agent"])
        return last["agent"]

    def run(*args):
        if args[:2] == ("pane", "send-text"):
            typed.append(args[3])
        if args[:2] == ("pane", "send-keys"):
            # 每個指令後面都要按 Enter,不然不會執行
            assert typed and args[3] == "Enter"
            typed[-1] += "⏎"
        return 0, ""

    monkeypatch.setattr(hr, "_agent", agent)
    monkeypatch.setattr(hr, "_run", run)
    monkeypatch.setattr(
        messaging, "_herdr_text", lambda *a: next(screens) if screens else screen,
    )
    return typed


def test_it_waits_for_the_turn_then_clears_and_picks_up(monkeypatch: pytest.MonkeyPatch, waiting) -> None:
    typed = _pane(monkeypatch, [
        # 這一輪結束:要連續兩次停著
        _agent("working"), _agent("idle"), _agent("working"), _agent("idle"), _agent("done"),
        _agent("done"),                          # 打 /clear 前再確認
        _agent("done", "s2"),                    # 換成新對話
        _agent("idle", "s2"), _agent("idle", "s2"),
        _agent("idle", "s2"),                    # 打 pickup 前再確認
    ])

    hr.restart("w1:p1", "s1", "")

    assert typed == ["/clear⏎", "/acg:pickup⏎"]


def test_a_draft_in_the_input_box_stops_it_before_typing(monkeypatch: pytest.MonkeyPatch, waiting) -> None:
    typed = _pane(monkeypatch, [_agent("idle")], screen="❯ something the user was typing\n")

    with pytest.raises(hr.RestartError, match="輸入框"):
        hr.restart("w1:p1", "s1", "")
    assert typed == []


def test_no_pickup_when_clear_did_not_start_a_new_conversation(monkeypatch: pytest.MonkeyPatch, waiting) -> None:
    typed = _pane(monkeypatch, [_agent("idle")])
    monkeypatch.setattr(hr, "STEP_LIMIT", -1.0)

    with pytest.raises(hr.RestartError, match="沒有接著 pickup"):
        hr.restart("w1:p1", "s1", "")
    assert typed == ["/clear⏎"]


def test_the_detached_half_types_only_a_pickup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "restart", lambda pane, session, thread: pytest.fail("ran"))
    assert hr.run_detached(["w1:p1", "", "t"]) == 1
    # 線名只會變成 /acg:pickup 的引數,不會變成別的指令
    assert hr.pickup_command("x; rm -rf ~") == "/acg:pickup 'x; rm -rf ~'"


def test_outside_herdr_it_says_to_clear_by_hand(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    with pytest.raises(hr.RestartError, match="不在 herdr"):
        hr.schedule()


@pytest.fixture
def in_pane(monkeypatch: pytest.MonkeyPatch) -> list:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.setenv("HERDR_SOCKET_PATH", "/x.sock")
    started: list = []
    monkeypatch.setattr(hr.subprocess, "Popen", lambda command, **kwargs: started.append(command))
    return started


def test_unsupported_kind_or_nameless_codex_agy_restart_is_refused(
    monkeypatch: pytest.MonkeyPatch, in_pane: list,
) -> None:
    monkeypatch.setattr(hr, "_agent", lambda pane: _agent("idle", kind="shell"))
    with pytest.raises(hr.RestartError, match="不是支援的 agent"):
        hr.schedule("t")
    assert in_pane == []

    for kind in ("codex", "agy"):
        monkeypatch.setattr(hr, "_agent", lambda pane, k=kind: _agent("idle", kind=k))
        with pytest.raises(hr.RestartError, match="交接線名稱"):
            hr.schedule("")
    assert in_pane == []


def test_codex_and_agy_schedule_with_thread_and_codex_can_probe_status(
    monkeypatch: pytest.MonkeyPatch, in_pane: list,
) -> None:
    monkeypatch.setattr(hr, "_require_pending", lambda thread: None)
    # Codex without agent_session schedules using PROBE_SESSION
    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "codex", "agent_status": "working"})
    monkeypatch.setattr(hr.pane_agents, "pane_pid", lambda pane, kind: None)
    assert hr.schedule("fix-flow") == "w1:p1"
    assert in_pane[-1][-3:] == ["w1:p1", hr.PROBE_SESSION, "fix-flow"]

    # Clean lock and test agy using presence lock session id
    hr._lock_path("w1:p1").unlink(missing_ok=True)
    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "agy", "agent_status": "working"})
    monkeypatch.setattr(hr.pane_agents, "pane_pid", lambda pane, kind: 777)
    monkeypatch.setattr(hr.pane_agents, "session_id", lambda agent, pid: "conv-agy-1")
    assert hr.schedule("agy-thread") == "w1:p1"
    assert in_pane[-1][-3:] == ["w1:p1", "conv-agy-1", "agy-thread"]


def test_without_a_handoff_left_nothing_is_started(monkeypatch: pytest.MonkeyPatch, in_pane: list) -> None:
    from ai_config import handoff

    monkeypatch.setattr(hr, "_agent", lambda pane: _agent("working"))
    monkeypatch.setattr(handoff, "own_threads", list)
    with pytest.raises(hr.RestartError, match="沒有待接"):
        hr.schedule()
    assert in_pane == []


def test_a_named_thread_is_picked_up_by_name(monkeypatch: pytest.MonkeyPatch, in_pane: list) -> None:
    monkeypatch.setattr(hr, "_agent", lambda pane: _agent("working"))
    monkeypatch.setattr(hr, "_require_pending", lambda thread: None)

    assert hr.schedule("GUI 改版") == "w1:p1"
    assert in_pane[0][-3:] == ["w1:p1", "s1", "GUI 改版"]


def test_another_conversation_in_the_pane_is_not_cleared(monkeypatch: pytest.MonkeyPatch, waiting) -> None:
    # 等的時候使用者 /exit 又 resume 了別段對話
    typed = _pane(monkeypatch, [_agent("idle", "other")])
    with pytest.raises(hr.RestartError, match="不是寫交接的那段"):
        hr.restart("w1:p1", "s1", "")
    assert typed == []


def test_a_draft_typed_after_clearing_stops_the_pickup(monkeypatch: pytest.MonkeyPatch, waiting) -> None:
    typed = _pane(
        monkeypatch, [_agent("idle"), _agent("idle"), _agent("idle"), _agent("idle", "s2")],
        screen=["❯\n", "❯ I was typing\n"],
    )
    with pytest.raises(hr.RestartError, match="打 /acg:pickup"):
        hr.restart("w1:p1", "s1", "")
    assert typed == ["/clear⏎"]


def test_a_failed_read_is_not_taken_for_a_new_conversation(monkeypatch: pytest.MonkeyPatch, waiting) -> None:
    typed = _pane(monkeypatch, [_agent("idle"), _agent("idle"), _agent("idle"), {}])
    monkeypatch.setattr(hr, "STEP_LIMIT", -1.0)
    with pytest.raises(hr.RestartError, match="沒有換新"):
        hr.restart("w1:p1", "s1", "")
    assert typed == ["/clear⏎"]


def _missing(name: str):
    raise ValueError("沒有這則交接")


def test_a_named_thread_that_is_not_waiting_is_refused(monkeypatch: pytest.MonkeyPatch, in_pane: list) -> None:
    from ai_config import handoff

    monkeypatch.setattr(hr, "_agent", lambda pane: _agent("working"))
    monkeypatch.setattr(handoff, "_load_or_fail", _missing)
    with pytest.raises(hr.RestartError, match="沒有清空"):
        hr.schedule("no-such-thread")
    assert in_pane == []


def test_a_frozen_build_gives_the_child_its_own_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.setenv("HERDR_SOCKET_PATH", "/x.sock")
    monkeypatch.setattr(hr, "_agent", lambda pane: _agent("working"))
    monkeypatch.setattr(hr, "_require_pending", lambda thread: None)
    monkeypatch.setattr(hr.sys, "frozen", True, raising=False)
    seen: list = []
    monkeypatch.setattr(hr.subprocess, "Popen", lambda command, **kwargs: seen.append(kwargs["env"]))
    hr.schedule("t")
    assert seen[0]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_a_pane_takes_one_restart_at_a_time(monkeypatch: pytest.MonkeyPatch, in_pane: list) -> None:
    monkeypatch.setattr(hr, "_agent", lambda pane: _agent("working"))
    monkeypatch.setattr(hr, "_require_pending", lambda thread: None)
    hr.schedule("t")
    with pytest.raises(hr.RestartError, match="已經排了一次"):
        hr.schedule("t")
    assert len(in_pane) == 1


def test_a_thread_taken_while_waiting_is_not_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = _pane(monkeypatch, [_agent("idle")])

    def taken(thread: str) -> None:
        raise hr.RestartError("已經結案或被接走了")

    monkeypatch.setattr(hr, "_require_pending", taken)
    with pytest.raises(hr.RestartError, match="被接走"):
        hr.restart("w1:p1", "s1", "t")
    assert typed == []


def test_a_thread_name_must_match_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import handoff

    other = type("Note", (), {"thread": "api/v2", "state": handoff.OPEN})()
    monkeypatch.setattr(handoff, "_load_or_fail", lambda name: other)
    with pytest.raises(hr.RestartError, match="另一條線"):
        hr._require_pending("api-v2")


def test_a_refused_send_stops_before_enter(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []

    def refuse(*args):
        calls.append(args[:2])
        return 1, '{"error":{"code":"pane_not_found"}}'

    monkeypatch.setattr(hr, "_run", refuse)
    with pytest.raises(hr.RestartError, match="沒能送出"):
        hr._type("w1:p1", "/clear")
    assert calls == [("pane", "send-text")]


def test_the_detached_half_runs_a_valid_request_and_frees_the_pane(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list = []
    monkeypatch.setattr(hr, "restart", lambda pane, session, thread: ran.append((pane, session, thread)))
    hr._lock_path("w1:p1").touch()
    assert hr.run_detached(["w1:p1", "s1", ""]) == 0
    assert ran == [("w1:p1", "s1", "")]
    assert not hr._lock_path("w1:p1").exists()


def test_a_pane_that_started_working_again_gets_nothing_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "_agent", lambda pane: _agent("working"))
    with pytest.raises(hr.RestartError, match="又開始跑"):
        hr._still("w1:p1", "s1")


def test_a_failed_detached_restart_is_logged_and_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import shared_hooks

    def boom(pane, session, thread):
        raise hr.RestartError("輸入框有字")

    logged: list = []
    shown: list = []
    monkeypatch.setattr(hr, "restart", boom)
    monkeypatch.setattr(shared_hooks, "_log", lambda name, message: logged.append((name, message)))
    monkeypatch.setattr(hr, "_run", lambda *a: shown.append(a) or (0, ""))
    assert hr.run_detached(["w1:p1", "s1", ""]) == 1
    assert logged == [(hr.COMMAND, "輸入框有字")]
    assert shown == [("notification", "show", "acg", "--body", "輸入框有字")]


def test_a_missing_herdr_does_not_break_the_failure_report(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import shared_hooks

    monkeypatch.setattr(shared_hooks, "_log", lambda name, message: None)
    monkeypatch.setattr(hr, "_run", lambda *a: (1, "herdr not found"))
    hr.report_failure(hr.COMMAND, "x")


def test_type_waits_enter_delay_1_2s_before_enter(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list = []
    monkeypatch.setattr(hr.time, "sleep", lambda s: events.append(("sleep", s)))
    monkeypatch.setattr(hr, "_run", lambda *a: events.append(("run", a)) or (0, ""))

    hr._type("w1:p1", "/new")

    assert events == [
        ("run", ("pane", "send-text", "w1:p1", "/new")),
        ("sleep", 1.2),
        ("run", ("pane", "send-keys", "w1:p1", "Enter")),
    ]


def test_codex_restart_probes_status_and_sends_new_and_claim_text(
    monkeypatch: pytest.MonkeyPatch, waiting,
) -> None:
    old_id = "019a0000-0000-7000-8000-000000000001"
    new_id = "019a0000-0000-7000-8000-000000000002"
    actions: list = []
    status_calls = 0

    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "codex", "agent_status": "idle"})
    monkeypatch.setattr(hr.pane_agents, "pane_pid", lambda pane, kind: None)

    def fake_run(*args):
        nonlocal status_calls
        actions.append(args)
        if args[:2] == ("pane", "send-text") and args[3] == "/status":
            status_calls += 1
        return 0, ""

    def fake_text(*args):
        # Return the Session card only after `/status` + Enter + two `Right` presses
        if len(actions) >= 2 and actions[-2:] == [
            ("pane", "send-keys", "w1:p2", "Right"),
            ("pane", "send-keys", "w1:p2", "Right"),
        ]:
            sid = old_id if status_calls == 1 else new_id
            return f"│ Session: {sid} │\n"
        return "› \x1b[2mAsk Codex to do anything\x1b[0m\n  gpt-5.4 · Context 95% left\n"

    monkeypatch.setattr(hr, "_run", fake_run)
    monkeypatch.setattr(messaging, "_herdr_text", fake_text)

    hr.restart("w1:p2", hr.PROBE_SESSION, "codex-thread")

    sent_texts = [a[3] for a in actions if a[:2] == ("pane", "send-text")]
    sent_keys = [a[3] for a in actions if a[:2] == ("pane", "send-keys")]
    assert sent_texts == [
        "/status",
        "/new",
        "/status",
        hr.pane_agents.CODEX.pickup_text("codex-thread"),
    ]
    assert sent_keys.count("Right") == 4
    assert sent_keys.count("Escape") == 2


def test_agy_restart_uses_clear_presence_session_and_claim_text(
    monkeypatch: pytest.MonkeyPatch, waiting,
) -> None:
    session_seq = iter(["conv-1", "conv-1", "conv-2", "conv-2"])
    current = {"id": "conv-1"}

    def fake_session_id(agent, pid):
        current["id"] = next(session_seq, current["id"])
        return current["id"]

    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "agy", "agent_status": "idle"})
    monkeypatch.setattr(hr.pane_agents, "pane_pid", lambda pane, kind: 500)
    monkeypatch.setattr(hr.pane_agents, "session_id", fake_session_id)
    monkeypatch.setattr(
        messaging, "_herdr_text",
        lambda *a: "─" * 20 + "\n> \x1b[38;5;8mAuto mode\x1b[0m\n" + "─" * 20 + "\n",
    )
    typed: list[str] = []
    monkeypatch.setattr(
        hr, "_run",
        lambda *a: (typed.append(a[3]) if a[:2] == ("pane", "send-text") else None) or (0, ""),
    )

    hr.restart("w1:p9", "conv-1", "agy-thread")

    assert typed == ["/clear", hr.pane_agents.AGY.pickup_text("agy-thread")]


def test_codex_restart_confirms_worktree_picker_on_current_worktree(
    monkeypatch: pytest.MonkeyPatch, waiting,
) -> None:
    old_id = "019a0000-0000-7000-8000-000000000011"
    new_id = "019a0000-0000-7000-8000-000000000012"
    actions: list = []
    status_calls = 0
    worktree_confirmed = False

    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "codex", "agent_status": "done"})
    monkeypatch.setattr(hr.pane_agents, "pane_pid", lambda pane, kind: None)

    def fake_run(*args):
        nonlocal status_calls, worktree_confirmed
        actions.append(args)
        if args[:2] == ("pane", "send-text") and args[3] == "/status":
            status_calls += 1
        if (
            args[:2] == ("pane", "send-keys")
            and args[3] == "Enter"
            and any(a[:2] == ("pane", "send-text") and a[3] == "/new" for a in actions)
            and not (len(actions) >= 2 and actions[-2][:2] == ("pane", "send-text"))
        ):
            worktree_confirmed = True
        return 0, ""

    worktree_menu = (
        "  Where should the new conversation run?\n\n"
        "› 1. Use current Git worktree  Keep using the current working directory\n"
        "  2. Create new Git worktree   Create a separate checkout\n\n"
        "  enter select · esc back\n"
    )

    def fake_text(*args):
        if len(actions) >= 2 and actions[-2:] == [
            ("pane", "send-keys", "w1:p2", "Right"),
            ("pane", "send-keys", "w1:p2", "Right"),
        ]:
            sid = old_id if status_calls == 1 else new_id
            return f"│ Session: {sid} │\n"
        if (
            any(a[:2] == ("pane", "send-text") and a[3] == "/new" for a in actions)
            and not worktree_confirmed
        ):
            return worktree_menu
        return "› \x1b[2mAsk Codex to do anything\x1b[0m\n  gpt-5.4 · Context 95% left\n"

    monkeypatch.setattr(hr, "_run", fake_run)
    monkeypatch.setattr(messaging, "_herdr_text", fake_text)

    hr.restart("w1:p2", hr.PROBE_SESSION, "codex-worktree")

    assert worktree_confirmed is True
    sent_texts = [a[3] for a in actions if a[:2] == ("pane", "send-text")]
    assert sent_texts == [
        "/status",
        "/new",
        "/status",
        hr.pane_agents.CODEX.pickup_text("codex-worktree"),
    ]


def test_codex_confirm_new_refuses_when_create_new_worktree_is_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        messaging,
        "_herdr_text",
        lambda *a: (
            "  Where should the new conversation run?\n"
            "  1. Use current Git worktree\n"
            "› 2. Create new Git worktree\n"
        ),
    )
    monkeypatch.setattr(hr, "_run", lambda *a: pytest.fail("must not press Enter on option 2"))
    with pytest.raises(hr.RestartError, match="未停在目前 worktree"):
        hr._confirm_codex_new("w1:p2")


def test_codex_schedule_resolves_real_pane_from_codex_thread_id(
    monkeypatch: pytest.MonkeyPatch, in_pane: list,
) -> None:
    sid = "019a0000-0000-7000-8000-000000000077"
    monkeypatch.setenv("HERDR_PANE_ID", "w4:p4")
    monkeypatch.setenv("CODEX_THREAD_ID", sid)
    monkeypatch.setattr(hr, "_require_pending", lambda thread: None)
    monkeypatch.setattr(hr.pane_agents, "resolve_codex_pane", lambda thread, fallback_pane="": "w1:p1G")
    monkeypatch.setattr(
        hr, "_agent",
        lambda pane: {"agent": "codex", "agent_status": "working"} if pane == "w1:p1G" else {},
    )

    assert hr.schedule("e2e-thread") == "w1:p1G"
    assert in_pane[-1][-3:] == ["w1:p1G", sid, "e2e-thread"]

    # Ambiguous Codex pane resolution refuses instead of clearing fallback pane.
    hr._lock_path("w1:p1G").unlink(missing_ok=True)
    monkeypatch.setattr(hr.pane_agents, "resolve_codex_pane", lambda thread, fallback_pane="": "")
    with pytest.raises(hr.RestartError, match="無法確認目前 Codex 對話"):
        hr.schedule("e2e-thread")


def test_codex_restart_with_explicit_thread_id_verifies_status_before_new(
    monkeypatch: pytest.MonkeyPatch, waiting,
) -> None:
    expected = "019a0000-0000-7000-8000-000000000031"
    other = "019a0000-0000-7000-8000-000000000099"
    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "codex", "agent_status": "done"})
    monkeypatch.setattr(hr.pane_agents, "pane_pid", lambda pane, kind: None)
    monkeypatch.setattr(hr, "_codex_status_session", lambda pane: other)
    monkeypatch.setattr(hr, "_run", lambda *a: pytest.fail("must not type /new on wrong Codex thread"))

    with pytest.raises(hr.RestartError, match="不是寫交接的那段"):
        hr.restart("w1:p1G", expected, "e2e-thread")


def test_agy_restart_uses_live_presence_lock_even_when_herdr_agent_session_stays_stale(
    monkeypatch: pytest.MonkeyPatch, waiting,
) -> None:
    stale_herdr = "conv-old-stale"
    lock_seq = iter([stale_herdr, stale_herdr, "conv-new-live", "conv-new-live"])
    current_lock = {"id": stale_herdr}

    def fake_session_id(agent, pid):
        assert pid == 888
        current_lock["id"] = next(lock_seq, current_lock["id"])
        return current_lock["id"]

    # herdr:antigravity_cli stays stuck on stale_herdr across /clear!
    monkeypatch.setattr(
        hr, "_agent",
        lambda pane: {
            "agent": "agy",
            "agent_status": "done",
            "agent_session": {"agent": "agy", "kind": "id", "value": stale_herdr},
        },
    )
    monkeypatch.setattr(hr.pane_agents, "pane_pid", lambda pane, kind: 888)
    monkeypatch.setattr(hr.pane_agents, "session_id", fake_session_id)
    monkeypatch.setattr(
        messaging, "_herdr_text",
        lambda *a: "─" * 20 + "\n>\n" + "─" * 20 + "\n",
    )
    typed: list[str] = []
    monkeypatch.setattr(
        hr, "_run",
        lambda *a: (typed.append(a[3]) if a[:2] == ("pane", "send-text") else None) or (0, ""),
    )

    hr.restart("w1:p1H", stale_herdr, "agy-thread")

    assert typed == ["/clear", hr.pane_agents.AGY.pickup_text("agy-thread")]
