"""The pane driver: the one place that types into herdr panes."""

import ast
import threading
from pathlib import Path
from types import SimpleNamespace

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


# --- a busy agent whose input box is off the screen for a moment ----------

_BOXES = {
    "back": f"{pane_fake.RULE}\n❯ \n{pane_fake.RULE}\n",
    "draft": f"{pane_fake.RULE}\n❯ 打到一半\n{pane_fake.RULE}\n",
    "never": "● Bash(pytest)\n  ⎿  Running…\n",
}


@pytest.mark.parametrize(("then", "refused"), [("back", ""), ("draft", "草稿"), ("never", "找不到輸入框")])
def test_a_message_waits_for_a_busy_agents_input_box(
    fake: pane_fake.FakeHerdr, then: str, refused: str,
) -> None:
    """2026-12-23: every helper's first report failed while its lead was running a tool."""
    pane = fake.add("w1:p1", kind="claude", status="working", real="cl-1", session="cl-1")
    started = fake.clock.now
    pane.screen_override = lambda _p: _BOXES["never" if fake.clock.now - started < 4 else then]

    if refused:
        with pytest.raises(pane_driver.PaneNotReady, match=refused):
            pane_driver.type_into_agent("w1:p1", "claude", "", "PONG", allow_working=True)
        assert fake.typed == [] and fake.keys == []
        assert fake.clock.now - started <= pane_driver.BOX_WAIT + 2
    else:
        pane_driver.type_into_agent("w1:p1", "claude", "", "PONG", allow_working=True)
        assert [text for _p, text in fake.typed] == ["PONG"]   # 只送一次


def test_only_messages_wait_for_the_input_box(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1")
    pane.screen_override = lambda _p: _BOXES["never"]
    started = fake.clock.now
    with pytest.raises(pane_driver.PaneNotReady):
        pane_driver.type_into_agent("w1:p1", "claude", "cl-1", "/clear")
    assert fake.clock.now - started < 1


# --- Claude's "Background work is running" question -----------------------

# Claude 2.1.353 在有背景 shell 時打 /exit 的實際畫面(tmux 擷取)
_REAL_BACKGROUND_DIALOG = """\
────────────────────────────────────────────────────────────────
  Background work is running
  The following will stop when you exit:

    shell · sleep 300

  ❯ 1. Exit and stop tasks
    2. Move to background and exit
    3. Stay

  enter to confirm · esc to cancel
"""


def test_the_background_work_question_is_recognised_only_at_the_bottom() -> None:
    assert pane_driver.background_exit_dialog(_REAL_BACKGROUND_DIALOG)
    assert pane_driver.background_exit_dialog("\x1b[1m" + _REAL_BACKGROUND_DIALOG + "\x1b[0m")
    # 對話裡貼過這段文字,但底部已經是一般的輸入框:不算
    quoted = _REAL_BACKGROUND_DIALOG + "\n".join(f"line {i}" for i in range(30)) + "\n❯ \n"
    assert not pane_driver.background_exit_dialog(quoted)
    assert not pane_driver.background_exit_dialog("Background work is running\n❯ \n")


@pytest.mark.parametrize(("footer", "shown"), [
    ("  ⏸ manual mode on · 1 shell · ↓ to manage", True),
    ("  ⏵⏵ accept edits on · 3 shells · ↓ to manage", True),
    ("  2 background shells · ↓ to manage", True),
    # shell 混著子代理時換一種寫法,子代理清單還會排在狀態列下面(2.1.357 實測)
    ("  ⏵⏵ auto mode on · 2 background tasks · ← 4 agents · ↓ to manage\n"
     "  ● main\n  ◯ general-purpose  Sleep 100 seconds   21s · ↓ 61.7k tokens\n"
     "  ◯ general-purpose  Sleep 45 seconds   2s · ↓ 61.4k tokens", True),
    ("  ⏵⏵ auto mode on (shift+tab to cycle) · ← 4 agents · ↓ to manage", False),
    ("  ⏸ manual mode on · ↓ to manage", False),
    ("  ⏸ manual mode on · 0 shells", False),
    ("  ? for shortcuts", False),
])
def test_the_status_line_tells_when_background_work_runs(
    fake: pane_fake.FakeHerdr, footer: str, shown: bool,
) -> None:
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1")
    pane.screen_override = lambda _p: f"{pane_fake.RULE}\n❯ \n{pane_fake.RULE}\n{footer}\n"
    assert pane_driver.background_work_shown("w1:p1") is shown


def test_text_in_the_conversation_is_not_the_status_line(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1")
    pane.screen_override = lambda _p: f"● 狀態列寫著\n  · 1 shell ·\n{pane_fake.RULE}\n❯ \n{pane_fake.RULE}\n"
    assert pane_driver.background_work_shown("w1:p1") is False


def test_exit_is_not_typed_while_the_status_line_counts_background_work(fake: pane_fake.FakeHerdr) -> None:
    """2026-12-23: the question popped up in the user's pane once a minute, only to be cancelled."""
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1", background=["shell · sleep 300"])

    with pytest.raises(pane_driver.BackgroundWorkRunning, match="沒有打 /exit"):
        pane_driver.exit_agent("w1:p1", pane_agents.CLAUDE, "cl-1", pane.pid)

    assert fake.typed == [] and fake.keys == []


def test_exit_with_unlisted_background_work_cancels_the_question_and_leaves_claude_running(
    fake: pane_fake.FakeHerdr,
) -> None:
    # 狀態列沒有列出來的背景工作:打了 /exit 才知道
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1", background=["workflow · review"])
    pid = pane.pid

    with pytest.raises(pane_driver.BackgroundWorkRunning, match="Esc"):
        pane_driver.exit_agent("w1:p1", pane_agents.CLAUDE, "cl-1", pid)

    # 只按了 Esc(等於 Stay),沒有選「Exit and stop tasks」或「Move to background and exit」
    assert [key for _pane, key in fake.keys] == ["Enter", "Escape"]   # Enter 是送出 /exit
    assert fake.typed_lines("w1:p1") == ["/exit"]
    assert pane.kind == "claude" and pane.pid == pid and not pane.exit_dialog
    assert pane.background == ["workflow · review"]


def test_exit_without_background_work_never_presses_esc(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1")
    pane_driver.exit_agent("w1:p1", pane_agents.CLAUDE, "cl-1", pane.pid)
    assert "Escape" not in [key for _pane, key in fake.keys] and pane.kind is None


def test_a_question_that_will_not_close_is_left_for_the_user(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p1", kind="claude", real="cl-1", session="cl-1", background=["workflow · review"])
    real_keys = fake._keys

    def deaf_to_esc(target: pane_fake.Pane, key: str) -> None:
        if key == "Escape":   # 確認框對 Esc 沒反應
            fake.keys.append((target.id, key))
        else:
            real_keys(target, key)

    fake._keys = deaf_to_esc

    with pytest.raises(pane_driver.ExitNotConfirmed, match="Stay"):
        pane_driver.exit_agent("w1:p1", pane_agents.CLAUDE, "cl-1", pane.pid)

    fake._keys = real_keys
    assert [key for _pane, key in fake.keys if key != "Enter"] == ["Escape"]
    assert pane.kind == "claude" and pane.background


# ─── agy's own log lines over the input box ───────────────────


def _agy_with_log_line(fake: pane_fake.FakeHerdr, draft: str = "") -> pane_fake.Pane:
    """2026-12-22: an idle agy printed a Go log line into its input box; a redraw takes it away."""
    pane = fake.add("w1:p9", kind="agy", real="c1", session="c1", draft=draft)
    log = "2026/12/22 11:13:55 Read loop (req 700): err=context canceled"

    def shown(target: pane_fake.Pane) -> str:
        if target.pid in fake.redrawn or ("w1:p9", "ctrl+l") in fake.keys:
            return fake._ui(target)
        return f"{pane_fake.RULE}\n> {log}\n{pane_fake.RULE}\n"

    pane.screen_override = shown
    return pane


@pytest.mark.parametrize("system", ["linux", "darwin", "win32"])
def test_agy_is_redrawn_before_its_box_counts_as_a_draft(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch, system: str,
) -> None:
    pane = _agy_with_log_line(fake)
    monkeypatch.setattr(pane_driver, "sys", SimpleNamespace(platform=system))
    assert pane_driver.read_box("w1:p9", "agy") == ("empty", "")
    # Linux 的 agy 不理 Ctrl+L,Windows 沒有視窗訊號
    assert (fake.keys, fake.redrawn) == (([("w1:p9", "ctrl+l")], []) if system == "win32" else ([], [pane.pid]))
    pane_driver.type_into_agent("w1:p9", "agy", "", "hi")
    assert fake.typed_lines() == ["hi"]


def test_a_real_agy_draft_survives_the_redraw_and_is_shown(fake: pane_fake.FakeHerdr) -> None:
    _agy_with_log_line(fake, draft="還沒打完")
    assert pane_driver.read_box("w1:p9", "agy") == ("draft", "還沒打完")
    with pytest.raises(pane_driver.PaneNotReady, match="「還沒打完」"):
        pane_driver.type_into_agent("w1:p9", "agy", "", "hi")
    assert fake.typed_lines() == []


def test_looking_only_or_a_busy_agy_is_never_redrawn(fake: pane_fake.FakeHerdr) -> None:
    pane = _agy_with_log_line(fake)
    assert pane_driver.read_box("w1:p9", "agy", redraw=False)[0] == "draft"
    pane.status = "working"
    with pytest.raises(pane_driver.PaneNotReady):
        pane_driver.type_into_agent("w1:p9", "agy", "", "hi", allow_working=True)
    assert fake.keys == fake.redrawn == fake.typed == []


def test_the_quoted_draft_comes_from_the_box_not_the_conversation(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p9", kind="agy", real="c1", session="c1")
    pane.screen_override = lambda _pane: (
        f"> 對話裡的引用\n{pane_fake.RULE}\n> \n第二行才有字\n{pane_fake.RULE}\n  model\n"
    )
    assert pane_driver.read_box("w1:p9", "agy") == ("draft", "第二行才有字")


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_only_agy_gets_a_redraw_key(fake: pane_fake.FakeHerdr, kind: str) -> None:
    fake.add("w1:p9", kind=kind, real="c1", session="c1", draft="x" * 80)
    state, draft = pane_driver.read_box("w1:p9", kind)
    assert state == "draft"
    assert draft == "x" * 60 + "…"
    assert fake.keys == fake.redrawn == []
