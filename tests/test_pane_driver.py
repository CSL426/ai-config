"""The pane driver: the one place that types into herdr panes."""

import ast
import threading
from pathlib import Path

import pane_fake
import pytest

from ai_config import pane_agents, pane_driver

SOURCE = Path(__file__).resolve().parent.parent / "ai_config"
_TYPING = {"send-text", "send-keys"}


def _typing_literals(tree: ast.AST) -> list[int]:
    return [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value in _TYPING
    ]


def test_only_the_pane_driver_types_into_panes() -> None:
    """Every keystroke into a herdr pane goes through pane_driver and its checks.

    Three copies of "check, then type" drifted apart before: one retried
    /exit into a blocked agent, one took a herdr outage for an exited agent,
    none shared a lock. A module that spells out `pane send-text` or
    `pane send-keys` itself has started a fourth copy.
    """
    found = []
    for path in sorted(SOURCE.rglob("*.py")):
        if path == SOURCE / "pane_driver.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found.extend(f"{path.relative_to(SOURCE.parent).as_posix()}:{line}" for line in _typing_literals(tree))
    assert found == []


def test_the_contract_sees_typing_spelled_as_arguments() -> None:
    tree = ast.parse('run("pane", "send-text", pane, text)\nrun("pane", "send-keys", pane, "Enter")\n')
    assert len(_typing_literals(tree)) == 2
    # 說明文字裡提到指令名稱不算
    assert _typing_literals(ast.parse('"type with `herdr pane send-text`"')) == []


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pane_fake.FakeHerdr:
    from ai_config import autoupdate

    monkeypatch.setattr(autoupdate, "state_dir", lambda: tmp_path / "state")
    return pane_fake.install(monkeypatch)


def test_text_and_enter_are_sent_separately_1_2_seconds_apart(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p1", kind="agy", real="c1")
    events: list = []
    real_run = pane_driver.run

    def run(*args, **kwargs):
        if args[:2] in {("pane", "send-text"), ("pane", "send-keys")}:
            events.append(("run", args))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(pane_driver, "run", run)
    monkeypatch.setattr(pane_driver.time, "sleep", lambda s: events.append(("sleep", s)))

    pane_driver.type_into_agent("w1:p1", pane_agents.AGY, "", "/clear")

    assert events == [
        ("run", ("pane", "send-text", "w1:p1", "/clear")),
        ("sleep", 1.2),
        ("run", ("pane", "send-keys", "w1:p1", "Enter")),
    ]


def test_a_refused_send_stops_before_enter(fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    calls: list = []

    def refuse(*args, **kwargs):
        if args[:2] in {("pane", "send-text"), ("pane", "send-keys")}:
            calls.append(args[:2])
            return 1, "", '{"error":{"code":"pane_not_found","message":"pane w1:p1 not found"}}'
        return real_run(*args, **kwargs)

    real_run = pane_driver.run
    monkeypatch.setattr(pane_driver, "run", refuse)
    with pytest.raises(pane_driver.PaneError, match="not found"):
        pane_driver.type_into_agent("w1:p1", pane_agents.CLAUDE, "s1", "/clear")
    assert calls == [("pane", "send-text")]


@pytest.mark.parametrize(("setup", "reason"), [
    ({"kind": None}, "沒有 agent"),
    ({"kind": "codex"}, "現在不是 claude"),
    ({"status": "blocked"}, "確認或問題畫面"),
    ({"status": "working"}, "正在忙"),
    ({"status": "unknown"}, "狀態是 unknown"),
    ({"draft": "half"}, "草稿"),
    ({"real": "other", "session": "other"}, "不是預期的那段對話"),
])
def test_type_into_agent_refuses_anything_it_cannot_confirm(
    fake: pane_fake.FakeHerdr, setup: dict, reason: str,
) -> None:
    fake.add("w1:p1", **{"kind": "claude", "real": "s1", "session": "s1", **setup})
    with pytest.raises(pane_driver.PaneError, match=reason):
        pane_driver.type_into_agent("w1:p1", pane_agents.CLAUDE, "s1", "/clear")
    assert fake.typed == []


def test_a_message_may_queue_into_a_busy_agent_but_never_into_a_blocked_one(
    fake: pane_fake.FakeHerdr,
) -> None:
    pane = fake.add("w1:p1", kind="claude", status="working", real="s1")
    pane_driver.type_into_agent("w1:p1", "claude", "", "hello", allow_working=True)
    assert fake.typed_lines() == ["hello"]

    pane.status = "blocked"
    with pytest.raises(pane_driver.PaneError, match="確認或問題畫面"):
        pane_driver.type_into_agent("w1:p1", "claude", "", "again", allow_working=True)


def test_a_codex_thread_is_pinned_by_its_process(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p1", kind="codex", real="t1")
    with pytest.raises(pane_driver.PaneError, match="沒有行程可以比對"):
        pane_driver.type_into_agent("w1:p1", pane_agents.CODEX, "t1", "/exit")
    with pytest.raises(pane_driver.PaneError, match="換了一個行程"):
        pane_driver.type_into_agent("w1:p1", pane_agents.CODEX, "t1", "/exit", pid=pane.pid + 1)
    assert fake.typed == []


def test_type_into_shell_needs_the_shell_back_and_the_old_process_gone(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p1", kind="claude", real="s1", session="s1")
    old = pane.pid
    with pytest.raises(pane_driver.PaneError, match="還有 agent"):
        pane_driver.type_into_shell("w1:p1", "claude -r s1", old)

    pane.registered = False   # herdr 已經放掉,但行程還在前景
    with pytest.raises(pane_driver.PaneError, match="shell 還沒回到前景"):
        pane_driver.type_into_shell("w1:p1", "claude -r s1", old)

    pane.kind, pane.registered = None, True
    fake.dead.add(old)
    fake.process_info_down = True
    with pytest.raises(pane_driver.PaneError, match="shell 還沒回到前景"):
        pane_driver.type_into_shell("w1:p1", "claude -r s1", old)

    fake.process_info_down = False
    pane_driver.type_into_shell("w1:p1", "claude -r s1", old)
    assert fake.typed_lines() == ["claude -r s1"]


def test_type_into_shell_checks_the_terminal(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p1", terminal="term_new")
    with pytest.raises(pane_driver.PaneError, match="終端已經換了"):
        pane_driver.type_into_shell("w1:p1", "ls", None, terminal="term_old")


def test_an_unanswered_query_is_not_an_empty_pane(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p1", kind="claude", real="s1")
    fake.queries_down = True
    with pytest.raises(pane_driver.HerdrUnavailable):
        pane_driver.agent("w1:p1")
    fake.queries_down = False
    fake.add("w1:p2")
    assert pane_driver.agent("w1:p2") is None


def test_the_pane_lock_is_reentrant_in_a_thread_and_exclusive_across_threads(
    fake: pane_fake.FakeHerdr,
) -> None:
    seen: list = []

    def other() -> None:
        try:
            with pane_driver.pane_lock("w1:p1"):
                seen.append("got it")
        except pane_driver.PaneBusy:
            seen.append("busy")

    with pane_driver.pane_lock("w1:p1"), pane_driver.pane_lock("w1:p1"):
        worker = threading.Thread(target=other)
        worker.start()
        worker.join()
        # 另一格不受影響
        with pane_driver.pane_lock("w1:p2"):
            pass
    assert seen == ["busy"]

    other()
    assert seen == ["busy", "got it"]


def test_the_status_probe_closes_the_card_even_when_it_finds_nothing(
    fake: pane_fake.FakeHerdr,
) -> None:
    pane = fake.add("w1:p1", kind="codex", real="not-a-uuid")
    with pytest.raises(pane_driver.PaneError, match="讀不到 Codex 的 session id"):
        pane_driver.codex_status_session("w1:p1", pane.pid)
    assert pane.overlay == -1
    assert [key for _p, key in fake.keys][-1] == "Esc"
