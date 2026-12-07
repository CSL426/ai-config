"""Naming long-running Claude sessions and keeping herdr's pane name in step."""

import json

import pytest

from ai_config import handoff_restart as hr
from ai_config import messaging, session_naming


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch, tmp_path) -> dict:
    from ai_config import autoupdate

    root = tmp_path / "claude"
    (root / "sessions").mkdir(parents=True)
    monkeypatch.setattr(session_naming, "CLAUDE_HOME", root)
    monkeypatch.setattr(session_naming, "_alive", lambda pid: True)
    monkeypatch.setattr(autoupdate, "state_dir", lambda: tmp_path / "state")
    written: dict = {}

    def add(pid: int, **record) -> None:
        record.setdefault("kind", "interactive")
        record.setdefault("entrypoint", "cli")
        (root / "sessions" / f"{pid}.json").write_text(json.dumps(record), encoding="utf-8")
        written[pid] = record

    written["add"] = add
    return written


def _prompt(session_id: str) -> dict:
    return {"hook_event_name": "UserPromptSubmit", "session_id": session_id, "cwd": "/w/proj"}


def test_the_first_session_of_a_project_is_asked_to_take_a_name_at_once(sessions: dict) -> None:
    sessions["add"](11, sessionId="s1", cwd="/w/proj")

    first = session_naming.nudge(_prompt("s1"))

    assert "proj-main" in first and "acg memory handoff name" in first
    assert session_naming.nudge(_prompt("s1")) == ""


def test_with_a_named_colleague_it_waits_before_asking(sessions: dict) -> None:
    sessions["add"](10, sessionId="s0", cwd="/w/proj", name="proj-main")
    sessions["add"](11, sessionId="s1", cwd="/w/proj")

    said = [session_naming.nudge(_prompt("s1")) for _ in range(session_naming.NUDGE_WHEN_OTHERS)]

    assert all(not line for line in said[:-1])
    assert "已經有取了名的長期 session" in said[-1]


@pytest.mark.parametrize("record", [
    {"name": "already"},
    {"kind": "background"},
    {"entrypoint": "sdk-cli"},
])
def test_named_or_one_off_sessions_are_left_alone(sessions: dict, record: dict) -> None:
    sessions["add"](11, sessionId="s1", cwd="/w/proj", **record)
    assert session_naming.nudge(_prompt("s1")) == ""


def test_the_pane_takes_the_session_name(sessions: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions["add"](11, sessionId="s1", cwd="/w/proj", name="proj-main")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    calls: list = []

    def fake(*args, timeout=10.0):
        calls.append(args)
        if args[:2] == ("agent", "get"):
            return {"result": {"agent": {"agent": "claude", "name": "old"}}}
        return {"result": {}}

    monkeypatch.setattr(messaging, "_herdr", fake)
    session_naming.sync_herdr(_prompt("s1"))

    assert ("agent", "rename", "w1:p1", "proj-main") in calls


def test_a_pane_already_named_right_is_not_renamed(sessions: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions["add"](11, sessionId="s1", cwd="/w/proj", name="proj-main")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    calls: list = []
    monkeypatch.setattr(messaging, "_herdr", lambda *a, timeout=10.0: calls.append(a) or {
        "result": {"agent": {"agent": "claude", "name": "proj-main"}}})
    session_naming.sync_herdr(_prompt("s1"))
    assert [call[:2] for call in calls] == [("agent", "get")]


@pytest.mark.parametrize(("name", "ok"), [
    ("Vman-main", "Vman-main"), ("  acg  ", "acg"), ("GUI 改版", "GUI 改版"),
    ("", ""), ("/clear", ""), ("a\nb", ""), ("x" * 41, ""),
])
def test_only_usable_names_pass(name: str, ok: str) -> None:
    assert session_naming.valid(name) == ok


def test_renaming_waits_for_the_turn_then_types_rename_and_names_the_pane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = iter([{"agent": "claude", "agent_status": s, "agent_session": {"value": "s1"}}
                   for s in ("working", "idle", "idle", "idle")])
    monkeypatch.setattr(hr, "_agent", lambda pane: next(states))
    monkeypatch.setattr(hr, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(hr.time, "sleep", lambda s: None)
    monkeypatch.setattr(messaging, "_herdr_text", lambda *a: "❯\n")
    typed: list = []
    monkeypatch.setattr(hr, "_run", lambda *a: typed.append(a) or (0, ""))
    renamed: list = []
    monkeypatch.setattr(messaging, "_herdr", lambda *a, timeout=10.0: renamed.append(a) or {"result": {}})

    session_naming.rename_now("w1:p1", "s1", "proj-main")

    assert ("pane", "send-text", "w1:p1", "/rename proj-main") in typed
    assert renamed == [("agent", "rename", "w1:p1", "proj-main")]


def test_outside_herdr_the_user_is_asked_to_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    assert session_naming.schedule("proj-main") == ""


def test_claude_codes_default_display_name_counts_as_unnamed(sessions: dict) -> None:
    sessions["add"](11, sessionId="s1", cwd="/w/proj", name="proj-46")
    assert session_naming.chosen_name({"name": "proj-46", "cwd": "/w/proj"}) == ""
    assert session_naming.chosen_name({"name": "proj-main", "cwd": "/w/proj"}) == "proj-main"
    assert "proj-main" in session_naming.nudge(_prompt("s1"))
