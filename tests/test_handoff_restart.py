"""Clearing and picking up again after a handoff, typed in through herdr."""

import pytest

from ai_config import handoff_restart as hr
from ai_config import messaging


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(hr.time, "sleep", lambda seconds: None)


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

    def herdr(*args, timeout=10.0):
        if args[:2] == ("pane", "send-text"):
            typed.append(args[3])
        return {"result": {"type": "ok"}}

    monkeypatch.setattr(hr, "_agent", agent)
    monkeypatch.setattr(messaging, "_herdr", herdr)
    monkeypatch.setattr(
        messaging, "_herdr_text", lambda *a: next(screens) if screens else screen,
    )
    return typed


def test_it_waits_for_the_turn_then_clears_and_picks_up(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = _pane(monkeypatch, [
        _agent("working"), _agent("idle"), _agent("working"), _agent("idle"), _agent("done"),
        _agent("done", "s2"), _agent("idle", "s2"), _agent("idle", "s2"),
    ])

    hr.restart("w1:p1", "s1", "/acg:pickup")

    assert typed == ["/clear", "/acg:pickup"]


def test_a_draft_in_the_input_box_stops_it_before_typing(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = _pane(monkeypatch, [_agent("idle")], screen="❯ something the user was typing\n")

    with pytest.raises(hr.RestartError, match="輸入框"):
        hr.restart("w1:p1", "s1", "/acg:pickup")
    assert typed == []


def test_no_pickup_when_clear_did_not_start_a_new_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = _pane(monkeypatch, [_agent("idle")])
    monkeypatch.setattr(hr, "STEP_LIMIT", -1.0)

    with pytest.raises(hr.RestartError, match="沒有接著 pickup"):
        hr.restart("w1:p1", "s1", "/acg:pickup")
    assert typed == ["/clear"]


def test_the_detached_half_types_only_a_pickup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "restart", lambda pane, session, pickup: pytest.fail("ran"))
    assert hr.run_detached(["w1:p1", "s1", "rm -rf ~"]) == 1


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


def test_only_a_claude_pane_is_restarted(monkeypatch: pytest.MonkeyPatch, in_pane: list) -> None:
    monkeypatch.setattr(hr, "_agent", lambda pane: _agent("idle", kind="codex"))
    with pytest.raises(hr.RestartError, match="不是 Claude"):
        hr.schedule()
    assert in_pane == []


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
    assert in_pane[0][-3:] == ["w1:p1", "s1", "/acg:pickup 'GUI 改版'"]


def test_another_conversation_in_the_pane_is_not_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    # 等的時候使用者 /exit 又 resume 了別段對話
    typed = _pane(monkeypatch, [_agent("idle", "other")])
    with pytest.raises(hr.RestartError, match="不是寫交接的那段"):
        hr.restart("w1:p1", "s1", "/acg:pickup")
    assert typed == []


def test_a_draft_typed_after_clearing_stops_the_pickup(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = _pane(
        monkeypatch, [_agent("idle"), _agent("idle"), _agent("idle", "s2")],
        screen=["❯\n", "❯ I was typing\n"],
    )
    with pytest.raises(hr.RestartError, match="打 /acg:pickup"):
        hr.restart("w1:p1", "s1", "/acg:pickup")
    assert typed == ["/clear"]


def test_a_failed_read_is_not_taken_for_a_new_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    typed = _pane(monkeypatch, [_agent("idle"), _agent("idle"), {}, _agent("idle")])
    monkeypatch.setattr(hr, "STEP_LIMIT", -1.0)
    with pytest.raises(hr.RestartError, match="沒有換新"):
        hr.restart("w1:p1", "s1", "/acg:pickup")
    assert typed == ["/clear"]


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
