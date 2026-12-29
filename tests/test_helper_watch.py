"""One-shot helpers are closed after they reported, and never with something unsaved."""

import json
import subprocess
from pathlib import Path

import pane_fake
import pytest

from ai_config import agent_helpers as helpers
from ai_config import helper_watch as watch
from ai_config import messaging, pane_agents, pane_driver, shared_hooks

LEAD, HELPER = "w1:p1", "w1:p2"
CONVERSATION = "dd48112c-33bc-4e01-bf9d-02a836d05319"


class Scene:
    """A lead, one agy helper it recruited, and the watcher looking every POLL_SECONDS."""

    def __init__(self, fake: pane_fake.FakeHerdr, cwd: Path) -> None:
        self.fake, self.cwd, self.seen = fake, cwd, {}
        self.lead = fake.add(LEAD, kind="claude", real="lead", session="lead")
        self.helper = fake.add(HELPER, kind="agy", real=CONVERSATION, session=CONVERSATION, terminal="term_2")
        self.path = helpers._state_path(HELPER)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.write(keep=False)

    def write(self, **changes: object) -> None:
        lead = {"pane_id": LEAD, "terminal_id": self.lead.terminal}
        record = watch.new_record(HELPER, lead, "agy", self.cwd, "審查", keep=False)
        record.update({"terminal_id": self.helper.terminal, "name": "小弟"}, **changes)
        self.path.write_text(json.dumps(record), encoding="utf-8")

    def wait(self, seconds: float) -> None:
        end = self.fake.clock.now + seconds
        while self.fake.clock.now < end:
            watch._round(watch._watched(watch._socket_key()), self.seen)
            self.fake.clock.sleep(watch.POLL_SECONDS)

    def report(self, then: str = "idle") -> None:
        """Report from inside a turn, the way a helper does, and end that turn."""
        self.helper.status = "working"
        watch.note_reported(HELPER, LEAD)
        self.helper.status = then

    def restart_watcher(self) -> None:
        self.seen = {}

    @property
    def open(self) -> bool:
        return HELPER in self.fake.panes

    @property
    def told(self) -> list[str]:
        return [text for pane, text in self.fake.typed if pane == LEAD]


@pytest.fixture
def scene(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Scene:
    fake = pane_fake.install(monkeypatch)
    monkeypatch.setattr(watch.time, "time", fake.clock.time)
    monkeypatch.setattr(helpers, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(shared_hooks, "_log", lambda *a: pytest.fail(f"unexpected failure: {a}"))
    monkeypatch.setattr(helpers, "pid_alive", lambda pid: False)
    cwd = tmp_path / "work"
    cwd.mkdir()
    return Scene(fake, cwd)


def test_a_helper_is_closed_ten_idle_minutes_after_it_reported(scene: Scene) -> None:
    scene.helper.status = "working"
    scene.wait(120)
    scene.report(then="working")
    scene.wait(60)
    scene.helper.status = "done"
    scene.wait(60)
    scene.helper.status = "idle"          # 有人看了那個分頁一眼
    scene.wait(watch.CLOSE_AFTER - 60)
    assert scene.open
    scene.wait(120)
    assert not scene.open
    assert scene.told == []
    assert list(scene.path.parent.glob("*")) == []
    assert [row["session"] for row in watch._closed()] == [CONVERSATION]


def test_a_follow_up_starts_the_wait_over(scene: Scene) -> None:
    scene.report()
    scene.wait(watch.CLOSE_AFTER - 120)
    watch.note_asked(HELPER)
    scene.helper.status = "working"
    scene.wait(watch.CLOSE_AFTER)
    assert scene.open
    scene.report()
    scene.wait(watch.CLOSE_AFTER + 120)
    assert not scene.open


@pytest.mark.parametrize("case", ["long", "right away", "between two looks", "watcher restarted"])
def test_work_somebody_typed_after_the_report_is_not_thrown_away(scene: Scene, case: str) -> None:
    """The user went on in the helper's own pane; its lead never got that result."""
    scene.report()
    scene.wait(5 if case == "right away" else 120)
    scene.helper.status = "working"
    if case != "between two looks":
        scene.wait(120)
    scene.helper.status = "idle"
    scene.wait(60)
    if case == "watcher restarted":
        scene.restart_watcher()
    scene.wait(watch.CLOSE_AFTER * 2)
    assert scene.open
    [message] = scene.told
    assert "新的進度" in message


def test_a_shell_left_behind_by_the_agent_is_never_closed(scene: Scene) -> None:
    scene.report()
    scene.wait(60)
    scene.helper.kind = None              # agent 結束了,使用者可能正在那個 shell 裡做事
    scene.wait(watch.CLOSE_AFTER * 3)
    assert scene.open
    assert scene.told == []
    assert watch._watched(watch._socket_key()) == {}


def test_waking_up_from_suspend_does_not_close_at_once(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    scene.report()
    scene.wait(60)
    wall = scene.fake.clock.time
    monkeypatch.setattr(watch.time, "time", lambda: wall() + 86400)
    scene.wait(watch.CLOSE_AFTER - 180)
    assert scene.open


def test_a_draft_just_cleared_leaves_time_to_type_again(scene: Scene) -> None:
    scene.helper.draft = "打到一半"
    scene.report()
    scene.wait(watch.CLOSE_AFTER + 60)
    looks = len(scene.fake.redrawn)
    scene.wait(watch.CLOSE_AFTER - 180)
    assert len(scene.fake.redrawn) == looks       # 不會每 30 秒去重畫他正在打字的窗格
    scene.helper.draft = ""
    scene.wait(60)
    assert scene.open


@pytest.mark.parametrize(("case", "reason"), [
    ("draft", "輸入框有草稿「打到一半」"), ("changes", "沒提交的修改"),
])
def test_a_helper_with_something_unsaved_stays_and_the_lead_is_told_once(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, case: str, reason: str,
) -> None:
    if case == "draft":
        scene.helper.draft = "打到一半"
    else:
        monkeypatch.setattr(watch, "_changes", lambda cwd: "changed-since-spawn")
    scene.report()
    scene.wait(watch.CLOSE_AFTER * 3)
    assert scene.open
    [message] = scene.told
    assert HELPER in message
    assert reason in message


def test_a_busy_helper_is_never_closed(scene: Scene) -> None:
    scene.report(then="working")
    scene.wait(watch.CLOSE_AFTER * 3)
    assert scene.open
    assert scene.told == []


@pytest.mark.parametrize(("screen", "status", "reason"), [
    ("", "idle", "沒有用 acg msg 回報"),
    ("Error 429: Individual quota reached. Resets in 44h", "idle", "額度用完"),
    ("", "blocked", "確認或問題畫面"),
])
def test_a_helper_that_stopped_without_reporting_is_only_pointed_out(
    scene: Scene, screen: str, status: str, reason: str,
) -> None:
    scene.helper.recent = [screen]
    scene.helper.status = status
    scene.wait(watch.CLOSE_AFTER * 4)
    assert scene.open
    [message] = scene.told
    assert reason in message
    # 又派了新工作,之後再停住要再講一次
    watch.note_asked(HELPER)
    scene.wait(watch.ASK_AFTER + 60)
    assert len(scene.told) == 2


def test_a_lead_that_cannot_take_a_message_is_told_later(scene: Scene) -> None:
    scene.lead.draft = "使用者正在打字"
    scene.wait(watch.ASK_AFTER * 2)
    assert scene.told == []
    scene.lead.draft = ""
    scene.wait(60)
    assert len(scene.told) == 1


def test_another_agent_in_the_leads_pane_is_not_told(scene: Scene) -> None:
    scene.lead.terminal = "term_someone_else"
    scene.wait(watch.ASK_AFTER * 3)
    assert scene.told == []


@pytest.mark.parametrize("change", [{"keep": True}, {"lead": None}, {"socket": "/other.sock"}])
def test_kept_older_and_foreign_helpers_are_left_alone(scene: Scene, change: dict) -> None:
    scene.write(**change)
    scene.report()
    assert watch._watched(watch._socket_key()) == {}
    assert watch.run_detached([]) == 0
    assert scene.open


def test_keep_works_until_the_last_moment(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    scene.report()
    scene.wait(watch.CLOSE_AFTER - 60)
    worth = watch._worth_keeping
    calls = []

    def then_kept(pane: str, record: dict) -> str:
        calls.append(pane)
        if len(calls) == 1:
            watch.keep(HELPER)       # 看過覺得可以關、還沒關的空檔
        return worth(pane, record)

    monkeypatch.setattr(watch, "_worth_keeping", then_kept)
    scene.wait(watch.CLOSE_AFTER)
    assert calls
    assert scene.open


def test_a_pane_reused_by_someone_else_is_not_touched(scene: Scene) -> None:
    scene.report()
    scene.helper.terminal = "term_other"
    assert watch.footer(HELPER, LEAD) == ""
    scene.wait(60)
    assert scene.path.is_file()                   # herdr 重開時名稱晚一點才恢復
    scene.wait(watch.CLOSE_AFTER * 2)
    assert scene.open
    assert list(scene.path.parent.glob("*")) == []


def test_the_watcher_ends_with_the_last_helper(scene: Scene) -> None:
    scene.report()
    assert watch.run_detached([]) == 0
    assert not scene.open


def test_the_watcher_gives_up_when_herdr_is_gone(scene: Scene) -> None:
    scene.report()
    scene.fake.down = True
    started = scene.fake.clock.now
    assert watch.run_detached([]) == 0
    assert watch.GIVE_UP_AFTER <= scene.fake.clock.now - started < watch.GIVE_UP_AFTER * 2
    assert scene.path.is_file()


def test_a_long_running_watcher_hands_over_to_the_installed_version(
    scene: Scene, monkeypatch: pytest.MonkeyPatch,
) -> None:
    handed: list = []
    monkeypatch.setattr(watch, "_start", handed.append)
    scene.helper.status = "working"
    assert watch.run_detached([]) == 0
    assert handed == [watch._socket_key()]


def test_a_herdr_that_does_not_answer_changes_nothing(scene: Scene) -> None:
    scene.report()
    scene.wait(60)
    scene.fake.down = True
    scene.wait(watch.CLOSE_AFTER * 2)
    scene.fake.down = False
    assert scene.open
    assert scene.path.is_file()


def test_a_report_tells_the_lead_the_helper_will_close(
    scene: Scene, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lead = messaging.Peer("claude", LEAD, "a", "herdr", "/w", "idle", via="herdr", pane=LEAD)
    helper = messaging.Peer("agy", HELPER, "b", "herdr", "/w", "idle", via="herdr", pane=HELPER)
    monkeypatch.setattr(messaging, "resolve", lambda target: lead if target == LEAD else helper)
    monkeypatch.setenv("HERDR_PANE_ID", HELPER)
    messaging.send(LEAD, "審查完成")
    assert "審查完成" in scene.told[0]
    assert f"acg agents keep {HELPER}" in scene.told[0]
    assert watch._stamp(scene.path, "reported")["order"] > watch._stamp(scene.path, "asked")["order"]

    monkeypatch.setenv("HERDR_PANE_ID", LEAD)
    messaging.send(HELPER, "再看一次")
    assert watch._stamp(scene.path, "asked")["order"] > watch._stamp(scene.path, "reported")["order"]
    assert "自動關閉" not in next(text for pane, text in scene.fake.typed if pane == HELPER)


def test_a_question_is_not_a_report_and_an_awaited_answer_is(
    scene: Scene, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lead = messaging.Peer("claude", LEAD, "a", "herdr", "/w", "idle", via="herdr", pane=LEAD)
    helper = messaging.Peer("agy", HELPER, "b", "herdr", "/w", "idle", via="herdr", pane=HELPER)
    monkeypatch.setattr(messaging, "resolve", lambda target: lead if target == LEAD else helper)
    sent: list = []
    monkeypatch.setattr(messaging, "send_herdr", lambda peer, body, tag, wait: sent.append(body) or "答案")

    monkeypatch.setenv("HERDR_PANE_ID", HELPER)
    _, reply = messaging.send(LEAD, "要用哪個版本?", wait=60)
    assert "自動關閉" not in sent[0]
    assert watch._stamp(scene.path, "reported")["order"] == 0
    # 小弟自己替回報加了 --wait(2026-12-23,Windows):要當場告訴它這不算
    assert reply.startswith("答案") and "不算回報" in reply and f"acg msg send {LEAD}" in reply

    monkeypatch.setenv("HERDR_PANE_ID", LEAD)
    assert messaging.send(HELPER, "補充問一下", wait=60)[1] == "答案"
    scene.wait(watch.CLOSE_AFTER + 60)
    assert scene.told == []                       # 答案已經拿到,不是「沒有回報」
    assert not scene.open


def test_a_question_nobody_answered_in_time_still_says_it_is_no_report(
    scene: Scene, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lead = messaging.Peer("claude", LEAD, "a", "herdr", "/w", "idle", via="herdr", pane=LEAD)
    monkeypatch.setattr(messaging, "resolve", lambda target: lead)

    def late(*_args):
        raise messaging.MessagingError("等了 15 秒還沒回完")

    monkeypatch.setattr(messaging, "send_herdr", late)
    monkeypatch.setenv("HERDR_PANE_ID", HELPER)
    with pytest.raises(messaging.MessagingError, match=r"(?s)15 秒.*不算回報"):
        messaging.send(LEAD, "PONG", wait=15)

    monkeypatch.setenv("HERDR_PANE_ID", LEAD)
    with pytest.raises(messaging.MessagingError) as caught:
        messaging.send(LEAD, "PONG", wait=15)
    assert "不算回報" not in str(caught.value)


@pytest.mark.parametrize("thread", [CONVERSATION, "11111111-2222-3333-4444-555555555555"])
def test_a_codex_report_only_closes_the_pane_whose_thread_it_is(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, thread: str,
) -> None:
    """Codex tools run under a shared daemon: which pane is writing is only a guess."""
    scene.helper.kind = "codex"
    scene.write(kind="codex")
    monkeypatch.setenv("CODEX_THREAD_ID", CONVERSATION)
    rollout = helpers.codex_archive.Rollout(scene.cwd, scene.cwd / "r.jsonl", thread, scene.cwd)
    monkeypatch.setattr(helpers.codex_archive, "pane_rollout", lambda *a: (rollout, {}))
    monkeypatch.setattr(helpers.codex_archive, "in_use", lambda row: False)
    monkeypatch.setattr(helpers.codex_archive, "archive", lambda *a: None)
    scene.report()
    monkeypatch.delenv("CODEX_THREAD_ID")
    scene.wait(watch.CLOSE_AFTER * 2)
    assert scene.open is (thread != CONVERSATION)
    if scene.open:
        assert ["確認不了" in text for text in scene.told] == [True]
    else:
        [row] = watch._closed()
        assert (row["session"], row["env"]["CODEX_HOME"]) == (CONVERSATION, str(scene.cwd))


def test_an_unverified_codex_thread_is_not_offered_for_reopening(
    scene: Scene, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scene.helper.kind = "codex"
    monkeypatch.setattr(helpers.codex_archive, "pane_rollout", lambda *a: None)
    assert "reopen" not in helpers.close(HELPER)
    assert watch._closed() == []


def test_unarchiving_uses_the_helpers_account_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import claude_plugin

    used: list = []
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: "/bin/codex")
    monkeypatch.setattr(watch.subprocess, "run", lambda argv, **options: used.append((argv, options["env"])))
    monkeypatch.setenv("CODEX_HOME", "/lead")
    monkeypatch.setenv("CODEX_SQLITE_HOME", "/lead-db")
    watch._unarchive(CONVERSATION, {"CODEX_HOME": "/helper"})
    [(argv, env)] = used
    assert argv[-2:] == ["unarchive", CONVERSATION]
    assert env["CODEX_HOME"] == "/helper"
    assert "CODEX_SQLITE_HOME" not in env


@pytest.mark.parametrize("session", ["--help", "x; rm -rf ~"])
def test_a_damaged_list_neither_unarchives_nor_types(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, session: str,
) -> None:
    watch.remember({"kind": "codex", "session": session, "label": "x", "cwd": str(scene.cwd), "env": {"EVIL": "1"}})
    monkeypatch.setattr(watch, "_unarchive", lambda *a: pytest.fail("changed Codex state"))
    monkeypatch.setenv("HERDR_PANE_ID", LEAD)
    with pytest.raises((ValueError, pane_driver.PaneError)):
        watch.reopen(session)
    assert scene.fake.typed == []


def test_an_interrupted_reopen_leaves_no_pane_behind(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", LEAD)
    created = scene.fake.add("w1:p7", terminal="term_7")
    monkeypatch.setattr(
        helpers, "_new_pane", lambda *a: {"pane_id": created.id, "terminal_id": created.terminal},
    )

    def interrupted(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(helpers, "_poll", interrupted)
    with pytest.raises(KeyboardInterrupt):
        helpers.open_pane("agy", scene.cwd, "x", "agy --conversation=x")
    assert "w1:p7" not in scene.fake.panes
    assert not helpers._state_path("w1:p7").exists()


def test_messages_cost_nothing_when_there_are_no_helpers(
    scene: Scene, monkeypatch: pytest.MonkeyPatch,
) -> None:
    watch.forget(scene.path)
    monkeypatch.setattr(pane_driver, "socket", lambda: pytest.fail("asked herdr"))
    assert watch.footer(LEAD, HELPER) == ""
    watch.note_asked(HELPER)
    watch.note_reported(LEAD, HELPER)
    watch.note_answered(HELPER)


def test_only_changes_made_since_the_start_count(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    assert watch._changes(tmp_path) == ""
    git("init", "-q")
    assert watch._changes(tmp_path) == ""
    (tmp_path / "a").write_text("x", encoding="utf-8")
    before = watch._changes(tmp_path)
    assert before
    assert watch._changes(tmp_path) == before
    (tmp_path / "b").write_text("x", encoding="utf-8")
    assert watch._changes(tmp_path) != before


@pytest.mark.parametrize(("kind", "session", "command"), [
    ("agy", CONVERSATION, f"agy --conversation={CONVERSATION}"),
    ("codex", CONVERSATION, f"codex resume {CONVERSATION}"),
])
def test_a_closed_helper_comes_back_and_stays(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, kind: str, session: str, command: str,
) -> None:
    watch.remember({"kind": kind, "session": session, "label": "小弟（審查）", "cwd": str(scene.cwd), "env": {}})
    unarchived: list = []
    monkeypatch.setattr(watch, "_unarchive", lambda *a: unarchived.append(a))
    monkeypatch.setenv("HERDR_PANE_ID", LEAD)
    created = scene.fake.add("w1:p7", terminal="term_7")

    def new_pane(caller: dict, panes: list, options: list) -> dict:
        assert str(scene.cwd) in options
        return {"pane_id": created.id, "terminal_id": created.terminal}

    monkeypatch.setattr(helpers, "_new_pane", new_pane)
    assert session in watch.reopen()
    assert "w1:p7" in watch.reopen(session[:8])
    assert command in next(text for pane, text in scene.fake.typed if pane == "w1:p7")
    assert bool(unarchived) is (kind == "codex")
    assert json.loads(helpers._state_path("w1:p7").read_text(encoding="utf-8"))["keep"] is True
    with pytest.raises(pane_driver.PaneError, match="找不到"):
        watch.reopen("ffff")


def test_panes_acg_did_not_open_are_listed_and_never_closed(scene: Scene) -> None:
    scene.fake.add("w1:p5", kind="agy", real="x", session="x", terminal="term_5")
    scene.report()
    scene.wait(watch.CLOSE_AFTER * 2)
    assert "w1:p5" in scene.fake.panes
    [line] = watch.strangers()
    assert line.startswith("w1:p5")


def test_the_watcher_is_started_only_when_missing(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list = []
    monkeypatch.setattr(watch, "_start", started.append)
    socket = watch._socket_key()
    with watch.exclusive_lock(watch._lock_name(socket)):
        watch.ensure_running()
    assert started == []
    watch.ensure_running()
    assert started == [socket]
    scene.write(keep=True)
    watch.ensure_running()
    assert len(started) == 1


def test_kinds_a_helper_can_be_are_kinds_acg_can_reopen() -> None:
    assert set(helpers._TOOL_NAMES) <= set(pane_agents.KINDS)


# ─── panes acg did not open ───────────────────────────────────

STRAY = "w1:p5"


@pytest.fixture
def stray(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> pane_fake.Pane:
    """The pane of 2026-12-29: opened by hand, no record, idle for days."""
    pane = scene.fake.add(
        STRAY, kind="agy", real=CONVERSATION, session=CONVERSATION, terminal="term_5", cwd=str(scene.cwd))
    scene.path.unlink()
    del scene.fake.panes[HELPER]
    monkeypatch.setenv("HERDR_PANE_ID", LEAD)
    return pane


def test_an_idle_stray_is_reported_first_and_closed_much_later(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD)
    scene.wait(watch.IDLE_TELL_AFTER - 60)
    assert scene.told == []
    scene.wait(180)
    [text] = scene.told
    assert STRAY in text and f"acg agents keep {STRAY}" in text
    scene.wait(watch.IDLE_CLOSE_AFTER - 600)
    assert STRAY in scene.fake.panes
    scene.wait(900)
    assert STRAY not in scene.fake.panes
    assert len(scene.told) == 1
    assert [row["session"] for row in watch._closed()] == [CONVERSATION]


def test_a_helper_recorded_by_an_older_acg_is_taken_in(scene: Scene, stray: pane_fake.Pane) -> None:
    path = helpers._state_path(STRAY)
    old = {"terminal_id": "term_5", "name": "根本神人", "agent_name": "helper-1"}
    stray.name = "helper-1"
    path.write_text(json.dumps(old), encoding="utf-8")
    watch.adopt(LEAD)
    record = watch._load(path)
    assert watch._adopted(record) and record["agent_name"] == "helper-1"


def test_an_unnamed_stray_gets_a_name_and_a_named_one_keeps_it(scene: Scene, stray: pane_fake.Pane) -> None:
    named = scene.fake.add("w1:p6", kind="codex", terminal="term_6", label="我的 Codex")
    watch.adopt(LEAD)
    assert stray.label.endswith("（Antigravity work）")
    assert named.label == "我的 Codex"


def test_using_a_stray_starts_the_wait_over(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD)
    scene.wait(watch.IDLE_TELL_AFTER + 120)
    scene.wait(watch.IDLE_CLOSE_AFTER - 600)
    stray.status = "working"
    scene.wait(60)
    stray.status = "idle"
    scene.wait(watch.IDLE_TELL_AFTER - 120)
    assert STRAY in scene.fake.panes and len(scene.told) == 1
    scene.wait(300)
    assert STRAY in scene.fake.panes and len(scene.told) == 2


@pytest.mark.parametrize("case", ["kept", "draft", "changes", "lead gone", "blocked"])
def test_a_stray_somebody_may_need_is_not_closed(scene: Scene, stray: pane_fake.Pane, case: str) -> None:
    subprocess.run(["git", "init", "-q", str(scene.cwd)], check=True)
    watch.adopt(LEAD)
    if case == "kept":
        watch.keep(STRAY)
    elif case == "draft":
        stray.draft = "還沒送出"
    elif case == "changes":
        (scene.cwd / "new.txt").write_text("x", encoding="utf-8")
    elif case == "lead gone":
        del scene.fake.panes[LEAD]
    else:
        stray.status = "blocked"
    scene.wait(watch.IDLE_TELL_AFTER + watch.IDLE_CLOSE_AFTER + 3600)
    assert STRAY in scene.fake.panes


def test_only_panes_beside_a_claude_session_are_taken_in(
    scene: Scene, stray: pane_fake.Pane, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = scene.fake.add("w1:p7", kind="codex", terminal="term_7", tab="w1:t2")
    watch.adopt(LEAD)
    assert not helpers._state_path("w1:p7").exists() and other.label == ""
    helpers._state_path(STRAY).unlink()
    watch.adopt("w1:p7")   # Codex 自己開 session 不收別人
    assert not helpers._state_path(STRAY).exists()


def test_a_report_from_a_stray_does_not_promise_ten_minutes(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD)
    assert watch.footer(STRAY, LEAD) == ""
    watch.note_reported(STRAY, LEAD)
    scene.wait(watch.CLOSE_AFTER * 2)
    assert STRAY in scene.fake.panes


def test_the_long_wait_starts_when_the_lead_hears_about_it(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD)
    scene.lead.status = "blocked"          # 老大整晚停在確認畫面
    scene.wait(watch.IDLE_TELL_AFTER + watch.IDLE_CLOSE_AFTER + 3600)
    assert scene.told == []
    scene.lead.status = "idle"
    scene.wait(watch.IDLE_CLOSE_AFTER - 600)
    assert len(scene.told) == 1 and STRAY in scene.fake.panes
    scene.wait(900)
    assert STRAY not in scene.fake.panes


def test_a_new_lead_is_told_before_anything_closes(
    scene: Scene, stray: pane_fake.Pane, monkeypatch: pytest.MonkeyPatch,
) -> None:
    subprocess.run(["git", "init", "-q", str(scene.cwd)], check=True)
    watch.adopt(LEAD)
    scene.wait(watch.IDLE_TELL_AFTER + watch.IDLE_CLOSE_AFTER - 1800)
    del scene.fake.panes[LEAD]
    scene.fake.add("w1:p9", kind="claude", real="b", session="b", terminal="term_9")
    before = watch._load(helpers._state_path(STRAY))["changes"]
    (scene.cwd / "new.txt").write_text("x", encoding="utf-8")
    watch.adopt("w1:p9")
    assert watch._load(helpers._state_path(STRAY))["changes"] == before
    (scene.cwd / "new.txt").unlink()
    scene.wait(watch.IDLE_CLOSE_AFTER - 600)
    assert [pane for pane, _ in scene.fake.typed].count("w1:p9") == 1
    assert STRAY in scene.fake.panes


def test_a_cleared_lead_is_told_again(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD, "one")
    scene.wait(watch.IDLE_TELL_AFTER + watch.IDLE_CLOSE_AFTER - 1800)
    assert len(scene.told) == 1
    watch.adopt(LEAD, "one")               # compact、resume:還是同一段對話
    assert watch._stamp(helpers._state_path(STRAY), "told-idle")["order"]
    watch.adopt(LEAD, "two")               # /clear
    scene.wait(watch.IDLE_CLOSE_AFTER - 600)
    assert len(scene.told) == 2 and STRAY in scene.fake.panes


def test_keep_said_while_a_pane_is_being_taken_in_wins(
    scene: Scene, stray: pane_fake.Pane, monkeypatch: pytest.MonkeyPatch,
) -> None:
    changes = watch._changes

    def slow(cwd: Path) -> str:
        monkeypatch.setattr(watch, "_changes", changes)
        watch.keep(STRAY)
        return changes(cwd)

    monkeypatch.setattr(watch, "_changes", slow)
    watch.adopt(LEAD)
    assert watch._load(helpers._state_path(STRAY))["keep"] is True


def test_the_start_hook_leaves_the_slow_part_to_the_background(
    scene: Scene, stray: pane_fake.Pane, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list = []
    monkeypatch.setattr(watch, "_start", lambda *args: started.append(args))
    monkeypatch.setattr(watch, "_changes", lambda cwd: pytest.fail("git ran in the hook"))
    watch.ensure_running("one")
    assert started == [(watch._socket_key(), LEAD, "one")]


def test_the_background_process_takes_in_what_the_hook_found(
    scene: Scene, stray: pane_fake.Pane, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch, "_watched", lambda socket: {})
    assert watch.run_detached([LEAD, "one"]) == 0
    assert watch._load(helpers._state_path(STRAY))["lead_session"] == "one"


def test_clearing_a_draft_does_not_close_the_pane_at_once(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD)
    stray.draft = "還沒送出"
    scene.wait(watch.IDLE_TELL_AFTER + watch.IDLE_CLOSE_AFTER + 600)
    assert len(scene.told) == 2
    stray.draft = ""
    scene.wait(watch.IDLE_CLOSE_AFTER - 1200)
    assert STRAY in scene.fake.panes


def test_an_older_watcher_does_not_take_an_adopted_pane_for_its_own(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD)
    record = watch._load(helpers._state_path(STRAY))
    assert not watch._one_shot(record)     # 1.0.205 只看這個
    assert watch._adopted(record)


def test_a_conversation_that_cannot_be_reopened_is_not_closed(
    scene: Scene, stray: pane_fake.Pane, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch, "describe", lambda *args: {})
    watch.adopt(LEAD)
    scene.wait(watch.IDLE_TELL_AFTER + watch.IDLE_CLOSE_AFTER + 600)
    assert STRAY in scene.fake.panes
    assert "接不回來" in scene.told[-1]


def test_an_agent_that_ended_leaves_no_record_behind(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD)
    stray.kind = None
    scene.wait(watch.ASK_AFTER + 120)
    assert not helpers._state_path(STRAY).exists() and scene.told == []


def test_keep_survives_a_herdr_restart(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD)
    watch.keep(STRAY)
    stray.terminal = "term_new"
    watch.adopt(LEAD)
    assert watch._load(helpers._state_path(STRAY))["keep"] is True


@pytest.mark.parametrize("renamed_later", [False, True])
def test_keep_survives_a_herdr_restart_for_a_pane_the_user_named(
    scene: Scene, stray: pane_fake.Pane, renamed_later: bool,
) -> None:
    stray.name = "" if renamed_later else "proj-main"
    watch.adopt(LEAD)
    watch.keep(STRAY)
    stray.name = "proj-main"
    watch.adopt(LEAD)
    stray.terminal = "term_new"
    watch.adopt(LEAD)
    assert watch._load(helpers._state_path(STRAY))["keep"] is True


def test_keep_before_the_pane_was_taken_in(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.keep(STRAY)
    watch.adopt(LEAD)
    scene.wait(watch.IDLE_TELL_AFTER + watch.IDLE_CLOSE_AFTER + 600)
    assert STRAY in scene.fake.panes and scene.told == []


def test_the_folder_the_agent_works_in_counts(
    scene: Scene, stray: pane_fake.Pane, monkeypatch: pytest.MonkeyPatch,
) -> None:
    panes = helpers._panes
    monkeypatch.setattr(helpers, "_panes", lambda: [
        {**pane, "cwd": "/home"} if pane["pane_id"] == STRAY else pane for pane in panes()])
    watch.adopt(LEAD)
    assert watch._load(helpers._state_path(STRAY))["cwd"] == str(scene.cwd)


def test_a_stray_whose_lead_closed_is_listed_again(scene: Scene, stray: pane_fake.Pane) -> None:
    watch.adopt(LEAD, "one")
    assert watch.strangers() == []
    del scene.fake.panes[LEAD]
    [line] = watch.strangers()
    assert line.startswith(STRAY)
    watch.keep(STRAY)
    assert watch.strangers() == []


@pytest.mark.parametrize("now", ["closed", "codex", "shell"])
def test_a_pane_is_not_closed_once_the_told_lead_is_gone(scene: Scene, stray: pane_fake.Pane, now: str) -> None:
    watch.adopt(LEAD, "one")
    scene.wait(watch.IDLE_TELL_AFTER + 120)
    assert len(scene.told) == 1
    if now == "closed":
        del scene.fake.panes[LEAD]
    else:
        scene.lead.kind = "codex" if now == "codex" else None
    scene.wait(watch.IDLE_CLOSE_AFTER * 2)
    assert STRAY in scene.fake.panes and len(scene.told) == 1


def test_without_a_session_nothing_is_taken_in(
    scene: Scene, stray: pane_fake.Pane, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list = []
    monkeypatch.setattr(watch, "_start", lambda *args: started.append(args))
    watch.ensure_running()
    assert started == []


def test_a_recruited_claude_does_not_become_the_lead(scene: Scene, stray: pane_fake.Pane) -> None:
    helpers._state_path(LEAD).write_text(json.dumps({"terminal_id": scene.lead.terminal}), encoding="utf-8")
    watch.adopt(LEAD)
    assert not helpers._state_path(STRAY).exists()


def test_the_two_waits_fit_in_one_watcher(scene: Scene) -> None:
    assert watch.IDLE_TELL_AFTER + watch.IDLE_CLOSE_AFTER < watch.LIFETIME
