"""`acg waiting`: which sessions wait for the user, and what they asked."""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_config import messaging, waiting
from ai_config.commands.waiting import run_waiting

SESSION = "11111111-2222-4333-8444-555555555555"
# 全形問號用編碼寫,編輯時才不會被悄悄換成半形
Q = "\uff1f"


def _assistant(*parts: dict, when: str = "2026-01-01T00:00:00Z", **extra) -> dict:
    return {"type": "assistant", "timestamp": when, "message": {"content": list(parts)}, **extra}


def _say(text: str, **extra) -> dict:
    return _assistant({"type": "text", "text": text}, **extra)


@pytest.fixture
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Write one idle Claude session's transcript and list what waits."""
    folder = tmp_path / "projects" / "-work"
    folder.mkdir(parents=True)
    monkeypatch.setattr("ai_config.transcripts._claude_home", lambda: tmp_path)

    def run(*records: dict, status: str = "idle") -> "list[waiting.Waiting]":
        lines = [json.dumps(record, ensure_ascii=False) for record in records]
        (folder / f"{SESSION}.jsonl").write_text("\n".join([*lines, '{"half": ']), encoding="utf-8")
        peer = messaging.Peer(tool="claude", id=SESSION, name="site", account="", cwd="/work", status=status)
        monkeypatch.setattr(messaging, "list_peers", lambda: [peer])
        return waiting.here()

    return run


@pytest.mark.parametrize("reply, asks", [
    (f"做好了。\n\n要我合併嗎{Q}\n\n結尾詞", (f"要我合併嗎{Q}",)),
    ("Done.\nShould I merge it?", ("Should I merge it?",)),
    (f"1. **要不要上線{Q}** 我建議先不要。\n2. **早收還是晚收{Q}** 建議晚收。", (f"要不要上線{Q}", f"早收還是晚收{Q}")),
    (f"看[這頁](https://x.invalid/?a=1)。可以嗎{Q}", (f"可以嗎{Q}",)),
    (f"> 對方問:好嗎{Q}\n| 欄{Q} | 值 |\n已經回了。", ()),
    (f"```\nwhat{Q}\n```\n完成。", ()),
    (f"為什麼會壞{Q}\n" + "說明。\n" * 20 + "已修好。", ()),
    ("都做完了。", ()),
])
def test_only_questions_near_the_end_count(reply: str, asks: tuple) -> None:
    assert waiting.questions(reply) == asks


def test_a_stopped_session_shows_its_question(claude) -> None:
    (item,) = claude(_say(f"舊的{Q}"), _say(f"要發版嗎{Q}"), {"type": "system"})
    assert (item.state, item.asks, item.since) == ("question", (f"要發版嗎{Q}",), "2026-01-01T00:00:00Z")


def test_a_subagents_question_is_not_the_sessions(claude) -> None:
    (item,) = claude(_say("全部完成,沒有要你決定的。"), _say(f"內部{Q}", isSidechain=True))
    assert (item.state, item.asks) == ("stopped", ("全部完成,沒有要你決定的。",))


def test_a_working_session_is_left_out(claude) -> None:
    assert claude(_say(f"要發版嗎{Q}"), status="busy") == []


def test_an_open_question_dialog_is_read_until_it_is_answered(claude) -> None:
    dialog = _assistant({
        "type": "tool_use", "name": "AskUserQuestion", "id": "t1", "input": {"questions": [{"question": f"哪一個{Q}"}]},
    })
    (item,) = claude(_say("先看。"), dialog)
    assert (item.state, item.asks) == ("dialog", (f"哪一個{Q}",))
    answer = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "A"}]}}
    (item,) = claude(_say("先看,這是說明。"), dialog, answer)
    assert item.state == "stopped"


def test_an_idle_codex_helper_is_listed_only_when_it_asks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    day = tmp_path / "sessions" / "2026" / "01" / "01"
    day.mkdir(parents=True)
    peer = messaging.Peer(tool="codex", id=SESSION, name="", account="", cwd="/work/repo", status="idle", home=tmp_path)
    monkeypatch.setattr(messaging, "list_peers", lambda: [peer])
    for message, count in (("做完了。", 0), (f"要改哪個{Q}", 1)):
        done = {"type": "task_complete", "last_agent_message": message}
        record = {"timestamp": "2026-01-01T00:00:00Z", "payload": done}
        (day / f"rollout-x-{SESSION}.jsonl").write_text(json.dumps(record), encoding="utf-8")
        found = waiting.here()
        assert len(found) == count
    assert found[0].name == "repo"


@pytest.fixture
def ssh(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(messaging, "list_peers", list)
    monkeypatch.setattr(waiting, "ssh_machines", lambda: [("lab", "me@lab.invalid")])

    def answer(stdout: str = "", code: int = 0, error: "Exception | None" = None) -> None:
        def run(argv, **kwargs):
            assert argv[0] == "ssh" and "BatchMode=yes" in argv and kwargs["timeout"]
            if error:
                raise error
            return subprocess.CompletedProcess(argv, code, stdout, "")

        monkeypatch.setattr(waiting.subprocess, "run", run)

    return answer


def test_another_machines_sessions_are_listed_with_its_name(ssh, capsys: pytest.CaptureFixture) -> None:
    ssh("motd\n" + waiting.dump([waiting.Waiting("question", "claude", "asr", asks=(f"要重訓嗎{Q}",))]) + "\n")
    assert run_waiting([]) == 0
    out = capsys.readouterr().out
    assert "[lab]" in out and f"要重訓嗎{Q}" in out


def test_what_another_machine_prints_cannot_drive_the_terminal(ssh, capsys: pytest.CaptureFixture) -> None:
    ssh(json.dumps([
        {"state": "question", "name": "a\x1b]0;owned\x07\nb", "asks": ["x\x1b[2Jy\u202e?"] * 9, "new": 1},
        {"state": "made-up", "name": "dropped"}, "junk",
    ]))
    assert run_waiting([]) == 0
    out = capsys.readouterr().out
    assert "\x1b]" not in out and "\x1b[2J" not in out and "\u202e" not in out and "dropped" not in out
    assert out.count("[2Jy") == waiting._MAX_ASKS


@pytest.mark.parametrize("reply, why", [
    ({"code": 255}, "連不上"),
    ({"error": subprocess.TimeoutExpired("ssh", 1)}, "連不上"),
    ({"stdout": "✗ 未知指令\n", "code": 1}, "先更新"),
    ({"stdout": "{}"}, "先更新"),
])
def test_a_machine_that_cannot_answer_is_named(ssh, capsys: pytest.CaptureFixture, reply: dict, why: str) -> None:
    ssh(**reply)
    assert run_waiting([]) == 0
    captured = capsys.readouterr()
    assert "lab:" in captured.out + captured.err and why in captured.out + captured.err


def test_a_saved_target_cannot_become_an_ssh_option(monkeypatch: pytest.MonkeyPatch) -> None:
    saved = [
        {"label": "ok", "target": "me@ok.invalid", "enabled": True},
        {"label": "bad", "target": "-oProxyCommand=x", "enabled": True},
        {"label": "off", "target": "me@off.invalid", "enabled": False},
    ]
    monkeypatch.setattr("ai_config.pane_driver.run", lambda *args, **kwargs: (0, json.dumps(saved), ""))
    assert waiting.ssh_machines() == [("ok", "me@ok.invalid")]


def test_here_asks_no_other_machine(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setattr(messaging, "list_peers", list)
    monkeypatch.setattr(waiting, "ssh_machines", lambda: pytest.fail("asked"))
    assert run_waiting(["--here", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert run_waiting(["--everything"]) == 1


def test_age_is_readable() -> None:
    now = datetime(2026, 1, 3, tzinfo=UTC)
    stamps = ("2026-01-02T23:58:00Z", "2026-01-02T20:00:00Z", "2026-01-01T00:00:00Z", "x")
    assert [waiting.age(at, now) for at in stamps] == ["2 分鐘", "4 小時", "2 天", ""]
