"""Reaching agents that run in herdr panes, Antigravity included."""

import os
import subprocess
import sys

import pane_fake
import pytest

from ai_config import messaging, pane_driver

AGENTS = {"result": {"agents": [
    {"agent": "agy", "agent_status": "idle", "cwd": "/w", "name": "agyy", "pane_id": "w1:p1"},
    {"agent": "codex", "agent_status": "blocked", "cwd": "/w", "pane_id": "w1:p2"},
]}}


@pytest.fixture(autouse=True)
def _driver_uses_the_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    pane_fake.route_driver_through_messaging(monkeypatch)


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(messaging.time, "sleep", sleeps.append)
    monkeypatch.setattr(messaging, "WAIT_POLL", 0.0)
    return sleeps


@pytest.fixture
def herdr(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def fake(*args, timeout=10.0, machine=""):
        calls.append(args)
        if args[:2] == ("agent", "list"):
            return AGENTS
        if args[:2] == ("agent", "get"):
            pane = args[2] if len(args) > 2 else ""
            match = next((a for a in AGENTS["result"]["agents"] if a["pane_id"] == pane), None)
            kind = match["agent"] if match else "agy"
            return {"result": {"agent": {"agent": kind, "agent_status": "idle"}}}
        return None

    def fake_run(*args, timeout=30.0, machine=""):
        calls.append(args)
        return 0, ""

    def fake_text(*args, machine=""):
        if args[:2] == ("pane", "read"):
            return ">\n" + "─" * 20 + "\n"
        return ""

    monkeypatch.setattr(messaging, "_herdr", fake)
    monkeypatch.setattr(messaging, "_herdr_run", fake_run)
    monkeypatch.setattr(messaging, "_herdr_text", fake_text)
    for source in ("claude_peers", "codex_peers", "agy_peers"):
        monkeypatch.setattr(messaging, source, list)
    return calls


def test_herdr_agents_are_listed_and_only_a_blocked_one_cannot_receive(herdr) -> None:
    peers = {peer.id: peer for peer in messaging.list_peers()}
    agy = peers["w1:p1"]
    assert (agy.tool, agy.name, agy.via, agy.unreachable) == ("agy", "agyy", "herdr", "")
    # 停在確認畫面的 agent,herdr 會拒絕打字進去
    assert peers["w1:p2"].unreachable


def test_no_herdr_means_no_herdr_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(messaging.shutil, "which", lambda name: None)
    assert messaging.herdr_peers() == []


def test_a_message_to_an_antigravity_in_herdr_is_typed_in_and_its_reply_read_back(
    herdr, _no_real_sleep, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def screen(*args, machine=""):
        if args[:2] == ("pane", "read"):
            return "─" * 40 + "\n>\n" + "─" * 40 + "\nGemini 3.8 Flash\n"
        body = next(call for call in herdr if call[:2] == ("pane", "send-text"))[3]
        first, *rest = body.split("\n")
        # agy 重印訊息時會換行,回答又剛好是訊息裡要求的那句話
        text = " ".join(rest)
        echoed = "\n".join(f"  {text[i:i + 20]}" for i in range(0, len(text), 20))
        return (f"> {first}\n{echoed}\n\n  AGY-OK add\n\n" + "─" * 40
                + "\n>\n" + "─" * 40 + "\nGemini 3.8 Flash | v1.2.17\n")

    monkeypatch.setattr(messaging, "_herdr_text", screen)
    peer, reply = messaging.send("agyy", "Reply with exactly one line: AGY-OK add",
                                 wait=60, sender="tester")

    assert peer.via == "herdr"
    send_text = next(call for call in herdr if call[:2] == ("pane", "send-text"))
    send_keys = next(call for call in herdr if call[:2] == ("pane", "send-keys"))
    assert send_text[2] == "w1:p1"
    assert send_keys == ("pane", "send-keys", "w1:p1", "Enter")
    assert 1.2 in _no_real_sleep
    assert reply == "AGY-OK add"


def test_herdr_refusing_the_prompt_is_reported(monkeypatch: pytest.MonkeyPatch, herdr) -> None:
    err = '{"error": {"code": "agent_blocked", "message": "agent agyy is blocked"}}'
    monkeypatch.setattr(messaging, "_herdr_run", lambda *a, timeout=30.0, machine="": (1, err))
    with pytest.raises(messaging.MessagingError, match="blocked"):
        messaging.send("agyy", "hello", sender="tester")


def _in_panes(monkeypatch: pytest.MonkeyPatch, panes: dict) -> None:
    monkeypatch.setattr(messaging, "_herdr_pane", lambda pid, socket_path: panes.get(pid, ""))


def test_a_session_in_a_herdr_pane_is_listed_once_by_whichever_can_receive(
    herdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    deaf = messaging.Peer("agy", "conv-1", "agyy", "", "", "open", pid=11, unreachable="收不到")
    hearing = messaging.Peer("codex", "thread-2", "cx", "set", "/w", "idle", pid=22)
    monkeypatch.setattr(messaging, "agy_peers", lambda: [deaf])
    monkeypatch.setattr(messaging, "codex_peers", lambda: [hearing])
    _in_panes(monkeypatch, {11: "w1:p1", 22: "w1:p2"})

    peers = messaging.list_peers()

    # 收不到的那份讓給 herdr;兩邊都收得到時留工具自己的管道
    assert [(p.tool, p.id, p.via) for p in peers] == [
        ("codex", "thread-2", ""), ("agy", "w1:p1", "herdr"),
    ]


def test_a_session_outside_herdr_stays_listed(herdr, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = messaging.Peer("agy", "conv-9", "other", "", "", "open", pid=33, unreachable="收不到")
    monkeypatch.setattr(messaging, "agy_peers", lambda: [outside])
    _in_panes(monkeypatch, {})

    assert [p.id for p in messaging.list_peers()] == ["conv-9", "w1:p1", "w1:p2"]


def _agy(via: str = "") -> messaging.Peer:
    return messaging.Peer("agy", "x", "", "herdr" if via else "", "", "open", via=via,
                          unreachable="" if via else "收不到")


@pytest.mark.parametrize(("peers", "outside"), [
    ([_agy()], True),
    ([_agy(), _agy("herdr")], False),  # 讀不到 /proc 時同一個 agy 會列兩次
    ([_agy(), _agy(), _agy("herdr")], True),
    ([_agy("herdr")], False),
])
def test_an_antigravity_outside_herdr_is_told_apart(peers: list, outside: bool) -> None:
    assert messaging.outside_herdr_agy(peers) is outside


@pytest.mark.parametrize("installed", [True, False])
def test_listing_an_antigravity_outside_herdr_says_how_to_reach_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, installed: bool,
) -> None:
    from ai_config.commands import msg

    monkeypatch.setattr(messaging, "list_peers", lambda: [_agy()])
    monkeypatch.setattr(msg.shutil, "which", lambda name: "/bin/herdr" if installed else None)

    assert msg.run_msg(["list"]) == 0

    out = capsys.readouterr()
    text = out.out + out.err
    assert "herdr" in text
    assert ("herdr.dev/install" in text) is not installed


@pytest.mark.parametrize("own", ["", "helper-df2ef410da8af8e4"])
def test_a_helper_is_listed_by_its_pane_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, own: str,
) -> None:
    from ai_config.commands import msg

    here = messaging.Peer("codex", "w1:p2", own, "herdr", "", "idle", via="herdr")
    far = messaging.Peer("codex", "w1:p2", "", "herdr", "", "idle", via="herdr", machine="other")
    monkeypatch.setattr(messaging, "list_peers", lambda: [here])
    monkeypatch.setattr(messaging, "remote_peers", lambda: ([far], []))
    monkeypatch.setattr(messaging, "pane_labels", lambda: {"w1:p2": "我的刀盾（Codex 審查）"})
    assert msg.run_msg(["list", "--remote"]) == 0
    mine, other = [line for line in capsys.readouterr().out.splitlines() if "w1:p2" in line]
    assert "我的刀盾（Codex 審查）" in mine and own not in mine.split()
    assert "(未命名)" in other


def test_a_merged_codex_goes_by_its_pane_name_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    from ai_config.commands import msg

    codex = messaging.Peer("codex", "01a27297-c45f", "", "set", "", "idle", pane="w1:p2")
    monkeypatch.setattr(messaging, "list_peers", lambda: [codex])
    monkeypatch.setattr(messaging, "pane_labels", lambda: {"w1:p2": "我的刀盾（Codex 審查）"})
    assert msg.run_msg(["list"]) == 0
    assert "我的刀盾（Codex 審查）" in capsys.readouterr().out
    found = messaging.resolve("我的刀盾（Codex 審查）", [codex])
    assert messaging._through_pane(found, "我的刀盾（Codex 審查）", 0)


def test_the_listed_pane_name_can_be_sent_to(monkeypatch: pytest.MonkeyPatch) -> None:
    peers = [messaging.Peer("codex", pane, "helper-1", "herdr", "", "idle", via="herdr") for pane in ("w1:p2", "w1:p3")]
    monkeypatch.setattr(messaging, "pane_labels", lambda: {"w1:p2": "我的刀盾（Codex 審查）", "w1:p3": ""})
    assert messaging.resolve("我的刀盾（Codex 審查）", peers).id == "w1:p2"


def test_no_hint_when_every_antigravity_can_receive(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    from ai_config.commands import msg

    monkeypatch.setattr(messaging, "list_peers", lambda: [_agy("herdr")])
    assert msg.run_msg(["list"]) == 0
    out = capsys.readouterr()
    assert "Antigravity" not in out.out + out.err


linux_only = pytest.mark.skipif(not os.path.exists("/proc/locks"), reason="needs /proc")


@linux_only
def test_the_holder_of_a_presence_lock_is_found(tmp_path) -> None:
    import fcntl

    lock = tmp_path / "conv.lock"
    lock.write_text("")
    with open(lock, "rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert messaging._lock_holder(lock) == os.getpid()
    assert messaging._lock_holder(lock) == 0


@linux_only
def test_the_herdr_pane_of_a_process_is_read_from_its_environment() -> None:
    # Popen 在 execve 途中就返回,那時新程式的環境還沒擺好;等它自己說開始了再讀
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(30)"],
        env={**os.environ, "HERDR_PANE_ID": "w7:p3", "HERDR_SOCKET_PATH": "/s/default.sock"},
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "up"
        assert messaging._herdr_pane(child.pid, "/s/default.sock") == "w7:p3"
        # 每個 herdr session 都有 w1:p1;別的 session 的窗格不算
        assert messaging._herdr_pane(child.pid, "/s/other.sock") == ""
        assert messaging._herdr_pane(child.pid, "") == ""
    finally:
        child.kill()
        child.wait()
    assert messaging._herdr_pane(0, "/s/default.sock") == ""


def test_what_antigravity_did_before_answering_is_not_the_reply() -> None:
    # 2026-10-06 對真的 agy 送測試訊息,它先讀檔、跑指令才回答
    body = "[acg 訊息 #482044,來自 tester]\nReply with exactly one line: DEDUP-OK"
    screen = "\n".join([
        "─" * 40,
        "> [acg 訊息 #482044,來自 tester]",
        "  Reply with exactly one line: DEDUP-OK",
        "",
        "▸ Thought for 5s, 254 tokens",
        "  先確認這個訊息怎麼送來的...",
        "",
        "● Read(~/.gemini/config/skills/acg/SKILL.md)",
        "● Bash(acg msg --help)",
        "● Read(~/ai-config/ai_config/messaging.py) (ctrl+o to expand)",
        "",
        "▸ Thought for 9s, 601 tokens",
        "  The system is receiving a test message and expects a specific single-line reply...",
        "  DEDUP-OK",
        "",
        "─" * 40,
        ">",
        "─" * 40,
        "Gemini 3.8 Flash (High) | v1.2.17",
    ])
    assert messaging._after_tag(screen, "482044", body) == "DEDUP-OK"


def test_a_codex_thread_is_dated_by_its_id() -> None:
    # UUIDv7:前 48 位元是建立時間的毫秒
    assert messaging._thread_born("01a10f73-cf7a-7a91-84c8-595668f1e519") == 1791260610.426
    assert messaging._thread_born("not-a-uuid") == 0.0
    assert messaging._thread_born("01a10f73-cf7a-4a91-84c8-595668f1e519") == 0.0  # v4 沒有時間


def _codex_in_pane(monkeypatch: pytest.MonkeyPatch, started: float, cwd: str = "/w") -> list:
    thread = messaging.Peer("codex", "01a10f73-cf7a-7a91-84c8-595668f1e519", "", "set", cwd, "idle")
    monkeypatch.setattr(messaging, "codex_peers", lambda: [thread])
    monkeypatch.setattr(messaging, "_codex_clients", lambda socket_path: [("w1:p2", started)])
    return [(p.tool, p.id[:13], p.via) for p in messaging.list_peers()]


def test_a_codex_started_in_a_pane_is_listed_once(herdr, monkeypatch: pytest.MonkeyPatch) -> None:
    # 2026-10-06 實測:client 12:23:29.79 啟動,thread 12:23:30.43 建立
    listed = _codex_in_pane(monkeypatch, started=1791260609.79)

    assert ("codex", "01a10f73-cf7a", "") in listed
    assert not any(pane == "w1:p2" for _tool, pane, _via in listed)


@pytest.mark.parametrize(("started", "cwd"), [
    (1791260500.0, "/w"),   # 很久以前開的 client 後來 /new 或 resume:對不上
    (1791260609.79, "/x"),  # 時間對得上但目錄不同
])
def test_a_codex_that_does_not_match_stays_listed_twice(
    herdr, monkeypatch: pytest.MonkeyPatch, started: float, cwd: str,
) -> None:
    listed = _codex_in_pane(monkeypatch, started=started, cwd=cwd)

    assert ("codex", "01a10f73-cf7a", "") in listed
    assert ("codex", "w1:p2", "herdr") in listed


@linux_only
def test_a_process_start_time_is_read() -> None:
    import time

    assert abs(messaging._started(os.getpid()) - time.time()) < 3600
    assert messaging._started(0) == 0.0


def test_a_merged_codex_keeps_its_herdr_name_and_pane(herdr, monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-10-06: a codex named rtest in herdr vanished from the list once merged."""
    thread = messaging.Peer("codex", "01a10f73-cf7a-7a91-84c8-595668f1e519", "", "set", "/w", "idle")
    monkeypatch.setattr(messaging, "codex_peers", lambda: [thread])
    monkeypatch.setattr(messaging, "_codex_clients", lambda socket_path: [("w1:p2", 1791260609.79)])
    named = {"result": {"agents": [
        {"agent": "codex", "agent_status": "idle", "cwd": "/w", "name": "rtest", "pane_id": "w1:p2"},
    ]}}
    monkeypatch.setattr(messaging, "_herdr", lambda *a, timeout=10.0: named if a[:2] == ("agent", "list") else None)

    peers = messaging.list_peers()

    assert [(p.id[:13], p.name, p.pane) for p in peers] == [("01a10f73-cf7a", "rtest", "w1:p2")]
    assert messaging.resolve("rtest", peers) is peers[0]
    assert messaging.resolve("w1:p2", peers) is peers[0]


@pytest.mark.parametrize(("env", "expected"), [
    ({"HERDR_SOCKET_PATH": "/given.sock", "HERDR_SESSION": "acgtest"}, "/given.sock"),
    ({"HERDR_SESSION": "acgtest"}, "/acgtest.sock"),
    ({}, "/default.sock"),
])
def test_the_herdr_session_is_the_one_herdr_itself_would_use(
    monkeypatch: pytest.MonkeyPatch, env: dict, expected: str,
) -> None:
    for name in ("HERDR_SOCKET_PATH", "HERDR_SESSION"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    sessions = {"sessions": [
        {"name": "default", "default": True, "socket_path": "/default.sock"},
        {"name": "acgtest", "default": False, "socket_path": "/acgtest.sock"},
    ]}
    monkeypatch.setattr(messaging, "_herdr", lambda *a, timeout=10.0: sessions)

    assert messaging._herdr_socket() == expected


def test_a_codex_in_a_herdr_pane_is_reached_through_herdr(herdr, monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-06: Codex's own channel delivered, then --wait failed on list_turns."""
    thread = messaging.Peer("codex", "01a10f73-cf7a-7a91-84c8-595668f1e519", "", "set", "/w", "idle")
    monkeypatch.setattr(messaging, "codex_peers", lambda: [thread])
    monkeypatch.setattr(messaging, "_codex_clients", lambda socket_path: [("w1:p2", 1791260609.79)])
    idle = {"result": {"agents": [
        {"agent": "codex", "agent_status": "idle", "cwd": "/w", "pane_id": "w1:p2"},
    ]}}
    calls: list = []

    statuses = iter(["idle", "working", "idle", "idle"])

    def fake(*args, timeout=10.0, machine=""):
        calls.append(args)
        if args[:2] == ("agent", "get"):
            return {"result": {"agent": {"agent": "codex", "agent_status": next(statuses, "idle")}}}
        return idle if args[:2] == ("agent", "list") else {"result": {}}

    def fake_run(*args, timeout=30.0, machine=""):
        calls.append(args)
        return 0, ""

    def fake_text(*args, machine=""):
        if args[:2] == ("pane", "read"):
            return "› \x1b[2mAsk Codex to do anything\x1b[0m\n  model · Context 95% left\n"
        return ""

    monkeypatch.setattr(messaging, "_herdr", fake)
    monkeypatch.setattr(messaging, "_herdr_run", fake_run)
    monkeypatch.setattr(messaging, "send_codex", lambda *a: pytest.fail("used Codex's own channel"))
    monkeypatch.setattr(messaging, "_herdr_text", fake_text)

    resolved = messaging.resolve("w1:p2")
    # 要確定是跟 thread 合併成一行的那份,不是 herdr 單獨列的那份
    assert (resolved.tool, resolved.pane, resolved.via) == ("codex", "w1:p2", "")
    peer, _reply = messaging.send("w1:p2", "hello", wait=30, sender="tester")

    assert peer.via == "herdr"
    assert next(call for call in calls if call[:2] == ("pane", "send-text"))[2] == "w1:p2"
    assert ("pane", "send-keys", "w1:p2", "Enter") in calls


def test_a_herdr_message_says_it_is_not_the_user_typing() -> None:
    body, tag = messaging.compose("hello", "tester")

    assert f"#{tag}" in body.splitlines()[0]
    assert "不是使用者本人輸入" in body.splitlines()[0]


CLAUDE_SCREEN = """❯ [acg 訊息 #abc123,來自 tester]
  Reply with: got it
  ⎿  10 agent types available

● got it, Claude Code

  word

✻ Sautéed for 5s · done 4:49 PM
                                                                        [ console ] [-]

──────────────────────────────────────────────────────────────── some-session ─
❯
────────────────────────────────────────────────────────────────────────────────
  Model | 89% left
"""

CODEX_SCREEN = """› [acg 訊息 #abc123,來自 tester]
  Reply with: got it
• got it
  word
  Worked for 8s • 4:48 PM
  └ Tip: Use /rename with no arguments to get a suggested name.
› Ask Codex to do anything
  model · Context 95% left
"""


@pytest.mark.parametrize("screen", [CLAUDE_SCREEN, CODEX_SCREEN], ids=["claude", "codex"])
def test_a_reply_ends_before_the_turn_summary_and_status_lines(screen: str) -> None:
    reply = messaging._after_tag(screen, "abc123", "[acg 訊息 #abc123]\nReply with: got it")

    assert reply.splitlines()[0].startswith("got it")
    assert reply.splitlines()[-1].strip() == "word"


def test_an_agent_on_a_saved_machine_is_reached_with_its_label(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []

    def fake(*args, timeout=10.0, machine=""):
        calls.append((machine, args))
        if args[:2] == ("agent", "list"):
            return {"result": {"agents": [
                {"agent": "codex", "agent_status": "idle", "cwd": "/h", "name": "far", "pane_id": "w1:p1"},
            ]}}
        if args[:2] == ("agent", "get"):
            return {"result": {"agent": {"agent": "codex", "agent_status": "idle"}}}
        return {"result": {}}

    def fake_run(*args, timeout=30.0, machine=""):
        calls.append((machine, args))
        return 0, ""

    def fake_text(*args, machine=""):
        calls.append((machine, args))
        if args[:2] == ("pane", "read"):
            return "› \x1b[2mAsk Codex to do anything\x1b[0m\n  model · Context 95% left\n"
        return ""

    monkeypatch.setattr(messaging, "_herdr", fake)
    monkeypatch.setattr(messaging, "_herdr_run", fake_run)
    monkeypatch.setattr(messaging, "herdr_machines", lambda: ["box"])
    monkeypatch.setattr(messaging, "_herdr_text", fake_text)
    # 這台只查名稱,不連 SSH;遠端只問被點名的那台
    monkeypatch.setattr(messaging, "list_peers", list)

    peer, _reply = messaging.send("w1:p1@box", "hello", sender="tester")

    assert (peer.machine, peer.label) == ("box", "far@box")
    machine, sent_text = next(call for call in calls if call[1][:2] == ("pane", "send-text"))
    assert machine == "box"
    assert ("box", ("pane", "send-keys", "w1:p1", "Enter")) in calls
    # 遠端那台找不到這台的寄件人:不附回覆指令
    assert "acg msg send" not in sent_text[3]
    assert messaging.resolve("far@box").id == "w1:p1"


def test_a_pane_id_without_a_saved_machine_stays_local(herdr, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(messaging, "herdr_machines", lambda: ["box"])
    with pytest.raises(messaging.MessagingError, match="找不到"):
        messaging.resolve("w1:p1@elsewhere")


def test_a_reply_is_not_cut_at_lines_that_only_look_like_the_end() -> None:
    screen = """› [acg 訊息 #abc123,來自 tester]
  Reply with: got it
• Worked for 3 days on that.
  Name        Value
  ----------  -----
  └ Tip: run make first
  ---------- details ----------
  word
  Worked for 8s • 4:48 PM
› Ask Codex to do anything
"""
    reply = messaging._after_tag(screen, "abc123", "[acg 訊息 #abc123]\nReply with: got it")

    assert [line.strip() for line in reply.splitlines()] == [
        "Worked for 3 days on that.", "Name        Value", "----------  -----",
        "└ Tip: run make first", "---------- details ----------", "word",
    ]


def test_a_local_name_with_an_at_sign_stays_local(herdr, monkeypatch: pytest.MonkeyPatch) -> None:
    here = messaging.Peer("claude", "s-1", "deploy@box", "", "/w", "idle")
    monkeypatch.setattr(messaging, "list_peers", lambda: [here])
    monkeypatch.setattr(messaging, "herdr_machines", lambda: pytest.fail("looked for a machine"))

    assert messaging.resolve("deploy@box") is here


def _merged_codex(monkeypatch: pytest.MonkeyPatch) -> list:
    thread = messaging.Peer("codex", "01a10f73-cf7a-7a91-84c8-595668f1e519", "task", "set", "/w",
                            "idle", pane="w1:p2")
    monkeypatch.setattr(messaging, "list_peers", lambda: [thread])
    sent: list = []
    monkeypatch.setattr(messaging, "send_codex", lambda peer, body: sent.append(("codex", peer.id)))
    monkeypatch.setattr(messaging, "send_herdr", lambda peer, body, tag, wait: sent.append(("herdr", peer.id)) or "")
    return sent


def test_a_codex_named_by_its_thread_keeps_its_own_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    # 窗格只靠啟動時間對上;那格 /new 過後顯示的已經是另一個 thread
    sent = _merged_codex(monkeypatch)
    messaging.send("task", "hello", sender="tester")
    assert sent == [("codex", "01a10f73-cf7a-7a91-84c8-595668f1e519")]


def test_a_codex_named_by_its_pane_goes_through_the_pane(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _merged_codex(monkeypatch)
    messaging.send("w1:p2", "hello", sender="tester")
    assert sent == [("herdr", "w1:p2")]


@pytest.mark.parametrize("wait", [0, 30])
def test_a_claude_in_a_pane_always_prefers_herdr(
    monkeypatch: pytest.MonkeyPatch, wait: float,
) -> None:
    claude = messaging.Peer("claude", "s-1", "cl", "", "/w", "idle", pid=5, pane="w1:p3")
    monkeypatch.setattr(messaging, "list_peers", lambda: [claude])
    sent: list = []
    monkeypatch.setattr(messaging, "send_claude", lambda peer, sender, text: sent.append("channel"))
    monkeypatch.setattr(messaging, "send_herdr", lambda peer, body, tag, w: sent.append(("herdr", peer.id)) or "")
    messaging.send("cl", "hello", wait=wait, sender="tester")
    assert sent == [("herdr", "w1:p3")]


def test_a_claude_outside_herdr_still_uses_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    claude = messaging.Peer("claude", "s-1", "cl", "", "/w", "idle", pid=5, pane="")
    monkeypatch.setattr(messaging, "list_peers", lambda: [claude])
    sent: list = []
    monkeypatch.setattr(messaging, "send_claude", lambda peer, sender, text: sent.append(("channel", peer.id)))
    monkeypatch.setattr(messaging, "send_herdr", lambda *a: pytest.fail("used herdr without a pane"))
    messaging.send("cl", "hello", wait=0, sender="tester")
    assert sent == [("channel", "s-1")]


def test_plain_claude_in_unnamed_herdr_pane_keeps_its_session_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = messaging.Peer(
        "claude", "s-1", "my-claude", "", "/w", "idle", pid=11, unreachable="用 claude-msg 開才收得到",
    )
    pane = messaging.Peer("claude", "w1:p1", "", "herdr", "/w", "idle", via="herdr")
    monkeypatch.setattr(messaging, "claude_peers", lambda: [plain])
    monkeypatch.setattr(messaging, "codex_peers", list)
    monkeypatch.setattr(messaging, "agy_peers", list)
    monkeypatch.setattr(messaging, "herdr_peers", lambda: [pane])
    monkeypatch.setattr(messaging, "_herdr_socket", lambda: "/s.sock")
    _in_panes(monkeypatch, {11: "w1:p1"})

    peers = messaging.list_peers()
    assert len(peers) == 1
    assert (peers[0].id, peers[0].name, peers[0].via, peers[0].unreachable) == ("w1:p1", "my-claude", "herdr", "")
    assert messaging.resolve("my-claude", peers) is peers[0]


def test_waiting_on_a_busy_agent_is_refused_before_typing(monkeypatch: pytest.MonkeyPatch) -> None:
    # 列表時還閒著,送之前再問一次已經在忙
    listed_idle = messaging.Peer("agy", "w1:p1", "a", "herdr", "/w", "idle", via="herdr")

    def fake(*args, **kwargs):
        if args[:2] == ("agent", "get"):
            assert args[2] == "w1:p1"
            return {"result": {"agent": {"agent": "agy", "agent_status": "working"}}}
        pytest.fail("typed into a busy pane")

    monkeypatch.setattr(messaging, "_herdr", fake)
    with pytest.raises(messaging.MessagingError, match="正在忙"):
        messaging.send_herdr(listed_idle, "body", "abc123", wait=30)


def test_a_herdr_timeout_says_the_message_may_have_arrived(monkeypatch: pytest.MonkeyPatch) -> None:
    far = messaging.Peer("claude", "w1:p1", "x", "herdr", "/w", "idle", via="herdr", machine="box")
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agent": {"agent": "claude", "agent_status": "idle"}}},
    )
    monkeypatch.setattr(messaging, "_herdr_text", lambda *a, **k: "❯\n" + "─" * 20 + "\n")
    monkeypatch.setattr(messaging, "_herdr_run", lambda *a, **k: (-1, "timeout"))
    with pytest.raises(messaging.MessagingError, match=r"box.*可能已經送到"):
        messaging.send_herdr(far, "body", "abc123", wait=0)


def test_an_unreachable_machine_is_not_reported_as_a_missing_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(messaging, "list_peers", list)
    monkeypatch.setattr(messaging, "herdr_machines", lambda: ["box"])
    monkeypatch.setattr(messaging, "_herdr", lambda *a, **k: {"error": {"code": "ssh_failed"}})
    with pytest.raises(messaging.MessagingError, match="連不到 box"):
        messaging.resolve("w1:p1@box")


def test_only_enabled_saved_machines_are_used(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import pane_driver

    listed = '[{"label": "on", "enabled": true}, {"label": "off", "enabled": false}]'
    monkeypatch.setattr(
        pane_driver, "run",
        lambda *a, **k: (0, listed, "") if a[:2] == ("machine", "list") else (-1, "", ""),
    )
    assert messaging.herdr_machines() == ["on"]


def test_an_unreadable_status_is_not_taken_for_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    listed_idle = messaging.Peer("agy", "w1:p1", "a", "herdr", "/w", "idle", via="herdr")
    monkeypatch.setattr(messaging, "_herdr", lambda *a, **k: (
        {"error": {"code": "x"}} if a[:2] == ("agent", "get") else pytest.fail("typed")
    ))
    with pytest.raises(messaging.MessagingError, match="讀不到"):
        messaging.send_herdr(listed_idle, "body", "abc123", wait=30)


@pytest.mark.parametrize(("tool", "screen", "expected"), [
    ("claude", "─" * 20 + "\n❯ \x1b[2m建議提示\x1b[0m\n" + "─" * 20 + "\n  Model\n", True),
    ("claude", "─" * 20 + "\n❯ draft\n" + "─" * 20 + "\n", False),
    ("claude", "─" * 20 + "\n❯ \n  line 2\n" + "─" * 20 + "\n", False),
    ("codex", "› \x1b[2mAsk Codex to do anything\x1b[0m\n  gpt-5.4 · Context 95% left\n", True),
    ("codex", "› \x1b[2mAsk Codex to do anything\x1b[0m\n\n  ? for shortcuts\n", True),
    ("codex", "› fix this bug\n  gpt-5.4 · Context 95% left\n", False),
    ("codex", "› \n  second draft line\n\n  gpt-5.4 · Context 95% left\n", False),
    ("agy", "─" * 20 + "\n> \x1b[2mAsk anything\x1b[0m\n" + "─" * 20 + "\nGemini\n", True),
    ("agy", "─" * 20 + "\n> half typed\n" + "─" * 20 + "\n", False),
    ("agy", "─" * 20 + "\n> \n  multiline draft\n" + "─" * 20 + "\n", False),
    ("codex", "Hooks need review\nPress Enter\n", False),
    # 窄窗格:狀態列折成兩行,第一行只有「模型 · Context」
    ("codex", "\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n\n"
              "  GPT-6.2-Sol high · Context\n  93% left · /tmp/w…\n  ← for agents\n", True),
    ("codex", "› fix the\n  wrapped bug\n\n  GPT-6.2-Sol high · Context\n  93% left · /tmp/w…\n", False),
    ("codex", "› \x1b[2mAsk Codex to do anything\x1b[0m\n\n  GPT-6.2-Sol default · /tmp/a/\n"
              "  b/work · master · 5h 98% left · weekly 49% left\n  ← for agents\n", True),
    ("codex", "› a · b\n\n  GPT-6.2-Sol default · /tmp/a/\n  b · 5h 98% left\n", False),
    # Codex 0.177 起輸入框上下各一條橫線(2026-12-13 openVman 窗格實際畫面)
    ("codex", "\x1b[38;2;128;128;128m" + "─" * 40 + "\x1b[0m\n"
              "\x1b[1m›\x1b[0m \x1b[0m\x1b[2mAsk Codex to do anything\x1b[0m\n"
              "\x1b[38;2;128;128;128m" + "─" * 40 + "\x1b[0m\n"
              "  GPT-6.2-Sol high · Context 100% left · ~/openVman · main · 5h 98% left · weekly 78%\n"
              "  left\n  ← for agents · ? for shortcuts      ⚠ 1 warning · f2 to view\n", True),
    ("codex", "─" * 40 + "\n› fix this bug\n" + "─" * 40 + "\n"
              "  GPT-6.2-Sol high · Context 100% left\n", False),
    ("codex", "─" * 40 + "\n› first line\n  second line\n" + "─" * 40 + "\n"
              "  GPT-6.2-Sol high · Context 100% left\n", False),
])
def test_input_empty_across_claude_codex_and_agy(tool: str, screen: str, expected: bool) -> None:
    assert messaging.input_empty(screen, tool) is expected


def test_typing_checks_box_sends_text_waits_1_2s_then_enter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = messaging.Peer("agy", "w1:p9", "helper", "herdr", "/w", "idle", via="herdr")
    events: list = []

    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agent": {"agent": "agy", "agent_status": "idle"}}},
    )
    monkeypatch.setattr(
        messaging, "_herdr_text",
        lambda *a, **k: events.append(("read", a)) or ("─" * 20 + "\n>\n" + "─" * 20 + "\n"),
    )
    monkeypatch.setattr(
        messaging, "_herdr_run",
        lambda *a, **k: events.append(("run", a)) or (0, ""),
    )
    monkeypatch.setattr(messaging.time, "sleep", lambda s: events.append(("sleep", s)))

    body, tag = messaging.compose("hello", "lead")
    messaging.send_herdr(peer, body, tag, wait=0)

    assert events == [
        ("read", ("pane", "read", "--source", "visible", "--format", "ansi", "w1:p9")),
        ("run", ("pane", "send-text", "w1:p9", body)),
        ("sleep", 1.2),
        ("run", ("pane", "send-keys", "w1:p9", "Enter")),
    ]
    assert "不是使用者本人輸入" in body.splitlines()[0]


@pytest.mark.parametrize(("tool", "screen", "pattern"), [
    ("claude", "❯ unsent draft\n" + "─" * 20 + "\n", "草稿"),
    ("codex", "› half a message\n  model · Context 95% left\n", "草稿"),
    ("agy", "> typing...\n" + "─" * 20 + "\n", "草稿"),
    ("claude", "Choose an option:\n1. Yes\n2. No\n", "找不到輸入框"),
    ("agy", "", "讀不到"),
])
def test_herdr_refuses_to_type_when_box_not_empty_or_unreadable(
    monkeypatch: pytest.MonkeyPatch, tool: str, screen: str, pattern: str,
) -> None:
    peer = messaging.Peer(tool, "w1:p1", "a", "herdr", "/w", "idle", via="herdr")
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agent": {"agent": tool, "agent_status": "idle"}}},
    )
    monkeypatch.setattr(messaging, "_herdr_text", lambda *a, **k: screen)
    monkeypatch.setattr(messaging, "_herdr_run", lambda *a, **k: pytest.fail("must not type"))
    redrawn: list = []
    monkeypatch.setattr(pane_driver, "_redraw_agy", lambda *a: redrawn.append(a))

    with pytest.raises(messaging.MessagingError, match=pattern):
        messaging.send_herdr(peer, "body", "abc123", wait=0)
    # agy 的 log 會印進輸入框:先重畫一次才算草稿
    assert redrawn == ([("w1:p1", "")] if tool == "agy" and screen else [])


def test_working_agent_without_wait_still_sends_when_box_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = messaging.Peer("claude", "w1:p1", "a", "herdr", "/w", "working", via="herdr")
    typed: list = []
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agent": {"agent": "claude", "agent_status": "working"}}},
    )
    monkeypatch.setattr(messaging, "_herdr_text", lambda *a, **k: "❯\n" + "─" * 20 + "\n")
    monkeypatch.setattr(messaging, "_herdr_run", lambda *a, **k: typed.append(a[:2]) or (0, ""))

    assert messaging.send_herdr(peer, "body", "abc123", wait=0) == ""
    assert typed == [("pane", "send-text"), ("pane", "send-keys")]


def test_blocked_agent_is_refused_before_typing_even_without_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = messaging.Peer("claude", "w1:p1", "a", "herdr", "/w", "idle", via="herdr")
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agent": {"agent": "claude", "agent_status": "blocked"}}},
    )
    monkeypatch.setattr(messaging, "_herdr_run", lambda *a, **k: pytest.fail("must not type"))

    with pytest.raises(messaging.MessagingError, match="確認或問題畫面"):
        messaging.send_herdr(peer, "body", "abc123", wait=0)


def test_wait_polls_through_working_and_transient_idle_until_settled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = messaging.Peer("claude", "w1:p1", "a", "herdr", "/w", "idle", via="herdr")
    # 1st get: pre-check idle; then working -> transient idle -> working -> idle -> idle
    states = iter(["idle", "working", "idle", "working", "idle", "idle"])
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agent": {"agent": "claude", "agent_status": next(states, "idle")}}},
    )
    monkeypatch.setattr(messaging, "_herdr_run", lambda *a, **k: (0, ""))
    monkeypatch.setattr(
        messaging, "_herdr_text",
        lambda *a, **k: (
            "❯\n" + "─" * 20 + "\n"
            if a[:2] == ("pane", "read")
            else "❯ [acg 訊息 #abc123,來自 x]\nhi\n● all done\n" + "─" * 20 + "\n❯\n"
        ),
    )

    reply = messaging.send_herdr(peer, "[acg 訊息 #abc123,來自 x]\nhi", "abc123", wait=30)
    assert reply == "all done"


def test_wait_stops_when_agent_becomes_blocked_mid_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = messaging.Peer("claude", "w1:p1", "a", "herdr", "/w", "idle", via="herdr")
    states = iter(["idle", "working", "blocked"])
    monkeypatch.setattr(
        messaging, "_herdr",
        lambda *a, **k: {"result": {"agent": {"agent": "claude", "agent_status": next(states, "blocked")}}},
    )
    monkeypatch.setattr(messaging, "_herdr_run", lambda *a, **k: (0, ""))
    monkeypatch.setattr(messaging, "_herdr_text", lambda *a, **k: "❯\n" + "─" * 20 + "\n")

    with pytest.raises(messaging.MessagingError, match="確認或問題畫面"):
        messaging.send_herdr(peer, "body", "abc123", wait=30)


@pytest.mark.parametrize(("fixture_name", "tool", "expected_state"), [
    ("agy-empty.ansi", "agy", "empty"),
    ("agy-draft.ansi", "agy", "draft"),
    ("agy-busy.ansi", "agy", "empty"),
    ("agy-empty-after-ctrlu.ansi", "agy", "empty"),
    ("codex-empty.ansi", "codex", "empty"),
    ("codex-draft.ansi", "codex", "draft"),
    ("codex-busy.ansi", "codex", "empty"),
])
def test_real_pane_ansi_fixtures_classify_input_box(
    fixture_name: str, tool: str, expected_state: str,
) -> None:
    from pathlib import Path

    fixture = Path(__file__).resolve().parent / "fixtures" / "panes" / fixture_name
    screen = fixture.read_text(encoding="utf-8")
    assert messaging._input_state(screen, tool) == expected_state
    assert messaging.input_empty(screen, tool) is (expected_state == "empty")


@pytest.mark.parametrize(("tool", "screen", "expected_state"), [
    # TrueColor RGB (38;2;r;g;b / 48;2;r;g;b) must NOT be treated as SGR dim (2)
    ("claude", "─" * 20 + "\n❯ \x1b[38;2;180;200;220mrgb draft\x1b[0m\n" + "─" * 20 + "\n", "draft"),
    ("codex", "\x1b[48;2;41;41;41m› \x1b[38;2;200;200;200mrgb draft\x1b[0m\n  model · Context 95% left\n", "draft"),
    ("agy", "─" * 20 + "\n> \x1b[38;2;180;200;220mrgb draft\x1b[0m\n" + "─" * 20 + "\n", "draft"),
    # 256-color index 2 (green) is NOT dim
    ("claude", "─" * 20 + "\n❯ \x1b[38;5;2mgreen draft\x1b[0m\n" + "─" * 20 + "\n", "draft"),
    # Colon-separated TrueColor is NOT dim
    ("claude", "─" * 20 + "\n❯ \x1b[38:2::180:200:220mcolon rgb\x1b[0m\n" + "─" * 20 + "\n", "draft"),
    # Combined dim + TrueColor bg IS dim; SGR 22 turns dim off while keeping text
    ("codex", "› \x1b[2;48;2;41;41;41mAsk Codex\x1b[0m\n  model · Context 95% left\n", "empty"),
    ("codex", "› \x1b[48;2;41;41;41;2mAsk Codex\x1b[0m\n  model · Context 95% left\n", "empty"),
    ("claude", "─" * 20 + "\n❯ \x1b[2mhint\x1b[22mreal draft\x1b[0m\n" + "─" * 20 + "\n", "draft"),
    # Antigravity bright-black/gray placeholder (38;5;8 or 90) vs gray horizontal rules
    (
        "agy",
        "\x1b[38;5;8m" + "─" * 20 + "\x1b[0m\n\x1b[38;5;12m> \x1b[38;5;8mAuto mode\x1b[0m\n"
        "\x1b[38;5;8m" + "─" * 20 + "\x1b[0m\n",
        "empty",
    ),
    ("agy", "─" * 20 + "\n> \x1b[90mhint\x1b[0m\n" + "─" * 20 + "\n", "empty"),
    # Multiline drafts whose continuation line starts with prompt marker
    ("agy", "─" * 20 + "\n> please review:\n  >\n" + "─" * 20 + "\n", "draft"),
    ("agy", "─" * 20 + "\n> \n  >\n" + "─" * 20 + "\n", "draft"),
    ("claude", "─" * 20 + "\n❯ please review:\n  ❯\n" + "─" * 20 + "\n", "draft"),
    ("claude", "─" * 20 + "\n❯ first line\n❯\n" + "─" * 20 + "\n", "draft"),
    ("codex", "› please review:\n  ›\n  model · Context 95% left\n", "draft"),
    ("codex", "› \n  ›\n  model · Context 95% left\n", "draft"),
    ("codex", "› first line\n›\n  model · Context 95% left\n", "draft"),
    ("codex", "› \n\n  second paragraph\n  model · Context 95% left\n", "draft"),
    # Modal between two rules with an old '>' quote above must not match as prompt
    ("agy", "● done\n> quoted line\n" + "─" * 20 + "\nAllow tool?\n1. Yes\n" + "─" * 20 + "\n", "no_prompt"),
])
def test_sgr_parser_and_multiline_draft_edge_cases(
    tool: str, screen: str, expected_state: str,
) -> None:
    assert messaging._input_state(screen, tool) == expected_state


@pytest.mark.parametrize(("response", "pattern"), [
    # herdr 沒回答不等於窗格裡沒有 agent,一樣不打字
    (None, "沒有回應"),
    ({"result": {}}, "讀不到"),
    ({"result": {"agent": None}}, "讀不到"),
    ({"error": {"code": "no_agent"}}, "讀不到"),
    ({"result": {"agent": {"agent_status": "idle"}}}, "現在不是 claude"),
    ({"result": {"agent": {"agent": "codex", "agent_status": "idle"}}}, "現在不是 claude"),
])
def test_send_herdr_wait_zero_refuses_missing_or_mismatched_agent(
    monkeypatch: pytest.MonkeyPatch, response: object, pattern: str,
) -> None:
    """When an agent exits back to a shell whose prompt is `❯ `, wait=0 must refuse."""
    peer = messaging.Peer("claude", "w1:p1", "a", "herdr", "/w", "idle", via="herdr")
    monkeypatch.setattr(messaging, "_herdr", lambda *a, **k: response)
    monkeypatch.setattr(messaging, "_herdr_text", lambda *a, **k: "❯ \n")
    monkeypatch.setattr(messaging, "_herdr_run", lambda *a, **k: pytest.fail("must not type into shell"))

    with pytest.raises(messaging.MessagingError, match=pattern):
        messaging.send_herdr(peer, "body", "abc123", wait=0)


# Claude 2.1.357 忙碌時的實際輸入框(herdr 擷取,2026-12-24):只有 ❯ 變暗,打進去的字照常
_BUSY_MARKER = "\x1b[0m\x1b[2m\x1b[38;5;7m❯\xa0\x1b[0m"


@pytest.mark.parametrize(("inside", "state", "draft"), [
    (_BUSY_MARKER, "empty", ""),
    (f"{_BUSY_MARKER}忙碌中的草稿", "draft", "忙碌中的草稿"),
    (f"{_BUSY_MARKER}\x1b[38;5;12m/model\x1b[0m", "draft", "/model"),
    (f"{_BUSY_MARKER}\n  第二行才有字", "draft", "第二行才有字"),
    (f"{_BUSY_MARKER}\x1b[2m建議的下一句\x1b[0m", "empty", ""),
    ("● 沒有提示符號,是選單", "no_prompt", ""),
])
def test_a_busy_claude_dims_its_prompt_marker_but_not_a_draft(inside: str, state: str, draft: str) -> None:
    """2026-12-24: every message to a working Claude was refused, "no input box"."""
    rule = "─" * 30
    screen = f"✽ Roosting… (13s)\n{rule}\n{inside}\n{rule}\n  ⏵⏵ auto mode on · esc to interrupt\n"
    assert messaging._input_state(screen, "claude") == state
    assert messaging.draft_text(screen, "claude") == draft
