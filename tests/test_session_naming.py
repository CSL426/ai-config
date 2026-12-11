"""Naming long-running Claude sessions and keeping herdr's pane name in step."""

import json

import pane_fake
import pytest

from ai_config import handoff_restart as hr
from ai_config import messaging, pane_driver, session_naming

CODEX_ID = "019a0000-0000-7000-8000-000000000002"


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch) -> None:
    pane_fake.route_driver_through_messaging(monkeypatch)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path) -> pane_fake.FakeHerdr:
    from ai_config import autoupdate

    monkeypatch.setattr(autoupdate, "state_dir", lambda: tmp_path / "state")
    return pane_fake.install(monkeypatch)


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


def test_the_pane_takes_the_session_name(
    sessions: dict, monkeypatch: pytest.MonkeyPatch, listing: None,
) -> None:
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


def test_a_pane_already_named_right_is_not_renamed(
    sessions: dict, monkeypatch: pytest.MonkeyPatch, listing: None,
) -> None:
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


def test_renaming_types_rename_and_names_the_pane(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p1", kind="claude", real="s1", session="s1")

    session_naming.rename_now("w1:p1", "s1", "proj-main")

    assert fake.typed_lines("w1:p1") == ["/rename proj-main"]
    assert pane.name == "proj-main"


def test_outside_herdr_the_user_is_asked_to_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    assert session_naming.schedule("proj-main") == ""


def test_claude_codes_default_display_name_counts_as_unnamed(sessions: dict) -> None:
    sessions["add"](11, sessionId="s1", cwd="/w/proj", name="proj-46")
    assert session_naming.chosen_name({"name": "proj-46", "cwd": "/w/proj"}) == ""
    assert session_naming.chosen_name({"name": "proj-main", "cwd": "/w/proj"}) == "proj-main"
    assert "proj-main" in session_naming.nudge(_prompt("s1"))


@pytest.mark.parametrize(("name", "expected"), [
    ("Vman-main", "vman-main"), ("GUI 改版", "gui"), ("記憶改善", ""),
    ("1-proj", "proj"), ("a  b__c", "a-b__c"), ("x" * 40, "x" * 32), ("---", ""),
])
def test_herdr_gets_a_name_it_accepts(name: str, expected: str) -> None:
    assert session_naming.herdr_name(name) == expected


def test_the_pane_gets_the_derived_name_while_claude_keeps_the_chosen_one(
    fake: pane_fake.FakeHerdr,
) -> None:
    pane = fake.add("w1:p1", kind="claude", real="s1", session="s1")
    session_naming.rename_now("w1:p1", "s1", "GUI 改版")
    assert fake.typed_lines("w1:p1") == ["/rename GUI 改版"]
    assert pane.name == "gui"


def test_a_name_herdr_cannot_take_skips_the_pane_rename_and_says_so(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import shared_hooks

    pane = fake.add("w1:p1", kind="claude", real="s1", session="s1")
    logged: list = []
    monkeypatch.setattr(shared_hooks, "_log", lambda name, message: logged.append(message))
    session_naming.rename_now("w1:p1", "s1", "記憶改善")
    assert pane.name == ""
    assert any("記憶改善" in message for message in logged)


def test_a_refused_pane_rename_is_reported(fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    real_call = pane_driver.call
    monkeypatch.setattr(
        pane_driver, "call",
        lambda *a, **k: {"error": {"code": "invalid_name"}} if a[:2] == ("agent", "rename")
        else real_call(*a, **k),
    )
    with pytest.raises(hr.RestartError, match="沒接受"):
        session_naming.rename_now("w1:p1", "s1", "proj-main")


def test_another_conversation_is_not_renamed(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p1", kind="claude", real="other", session="other")
    with pytest.raises(hr.RestartError, match="不是要取名的那段"):
        session_naming.rename_now("w1:p1", "s1", "proj-main")
    assert fake.typed == []


def test_the_detached_rename_failure_is_logged_and_shown(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import shared_hooks

    def boom(pane, session, name):
        raise hr.RestartError("輸入框有字")

    monkeypatch.setattr(session_naming, "rename_now", boom)
    monkeypatch.setattr(shared_hooks, "_log", lambda name, message: None)
    assert session_naming.run_detached(["w1:p1", "s1", "proj-main"]) == 1
    assert [pane_fake.BINARY, "notification", "show", "acg", "--body", "輸入框有字"] in fake.argv


def test_rename_now_supports_codex_and_agy_panes(fake: pane_fake.FakeHerdr) -> None:
    # Codex:先用 /status 確認是同一段對話,再打 /rename,並改 herdr 的名字
    codex = fake.add("w1:p2", kind="codex", real=CODEX_ID, session="herdr-hint-ignored")
    session_naming.rename_now("w1:p2", CODEX_ID, "worker-one")
    assert fake.typed_lines("w1:p2") == ["/status", "/rename worker-one"]
    assert codex.name == "worker-one"

    # agy 沒有 /rename:不打字,只改 herdr 的名字
    agy = fake.add("w1:p9", kind="agy", real="conv-3")
    session_naming.rename_now("w1:p9", "conv-3", "reviewer")
    assert fake.typed_lines("w1:p9") == []
    assert agy.name == "reviewer"


def test_codex_handoff_name_without_proc_reports_proc_reason(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config import pane_agents
    from ai_config.commands import memory_handoff

    fake.add("w1:p2", kind="codex", status="working", real=CODEX_ID)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p2")
    monkeypatch.setenv("CODEX_THREAD_ID", CODEX_ID)
    monkeypatch.setattr(pane_agents, "resolve_codex_pane", lambda thread, fallback_pane="": "w1:p2")
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(pane_agents, "pane_pid", lambda *a, **k: None)

    assert memory_handoff._handoff(["name", "worker"]) == 1
    captured = capsys.readouterr()
    assert "/proc" in captured.err
    assert "不在 herdr 窗格裡" not in captured.out + captured.err
