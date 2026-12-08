import contextlib
import re
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from ai_config import agent_helpers as helpers
from ai_config import messaging
from ai_config.commands.agents_helpers import run_agents_helper

LEAD = "w1:p1"
HELPER = "w1:p2"
SESSION = "019bb8db-4d20-78ec-b186-898035edd755"


def pane(pane_id, *, kind=None, status="idle", workspace="w1", tab="w1:t1"):
    return {
        "pane_id": pane_id, "terminal_id": f"term_{pane_id}",
        "workspace_id": workspace, "tab_id": tab, "agent": kind, "agent_status": status,
    }


@pytest.fixture
def herdr(monkeypatch, tmp_path):
    lead = pane(LEAD, kind="claude", status="working")
    child = pane(HELPER)
    rows = {LEAD: lead}
    calls = []
    startup = [0, ""]
    screens = {}

    def query(*args, **kwargs):
        calls.append(args)
        match args[:2]:
            case ("pane", "current"):
                payload = {"pane": lead}
            case ("pane", "list"):
                payload = {"panes": list(rows.values())}
            case ("pane", "get") | ("agent", "get"):
                payload = {args[0]: rows[args[2]]}
            case ("pane", "split"):
                rows[HELPER] = child
                payload = {"pane": child}
            case ("tab", "create"):
                rows[HELPER] = child
                payload = {"root_pane": child}
            case ("pane", "rename"):
                rows[args[2]]["label"] = args[3]
                payload = {}
            case ("pane", "close"):
                del rows[args[2]]
                payload = {}
            case _:
                pytest.fail(f"unexpected herdr query: {args!r}")
        return {"result": payload}

    def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("agent", "start"):
            child["agent"] = args[4]
        return tuple(startup)

    monkeypatch.setenv("HERDR_PANE_ID", LEAD)
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(tmp_path / "herdr.sock"))
    monkeypatch.setattr(helpers, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(helpers.paths, "SCRIPT_DIR", tmp_path)
    monkeypatch.setattr(helpers, "exclusive_lock", lambda _: contextlib.nullcontext(True))
    monkeypatch.setattr(helpers, "choice", lambda xs: xs[0])
    monkeypatch.setattr(helpers.handoff, "load_all", list)
    monkeypatch.setattr(helpers.keepalive_runner, "codex_homes", list)
    monkeypatch.setattr(helpers.pane_agents, "pane_pid", lambda *_: None)
    monkeypatch.setattr(messaging, "_herdr", query)
    monkeypatch.setattr(messaging, "_herdr_run", command)
    monkeypatch.setattr(messaging, "_herdr_text", lambda *args, **_: screens.get(args[-1], ""))
    return SimpleNamespace(rows=rows, calls=calls, startup=startup, screens=screens)


@pytest.mark.parametrize("tab_count", [1, 5])
def test_spawn_uses_caller_layout_and_initial_brief(herdr, tmp_path, tab_count):
    (tmp_path / "claude").mkdir()
    (tmp_path / "claude" / "helper-names.txt").write_text("甲\n乙\n", encoding="utf-8")
    herdr.rows["w2:p1"] = {**pane("w2:p1", workspace="w2", tab="w2:t1"), "label": "甲（Codex 任務）"}
    for index in range(3, tab_count + 2):
        herdr.rows[f"w1:p{index}"] = pane(f"w1:p{index}", kind="agy", status="working")
    brief = tmp_path / "brief with spaces.md"
    brief.write_text("# work\n", encoding="utf-8")

    assert "乙（Claude 新任務）" in helpers.spawn("claude", name="新任務", cwd=tmp_path, brief=brief)
    create = next(call for call in herdr.calls if call[:2] in {("pane", "split"), ("tab", "create")})
    expected = ("tab", "create", "--workspace", "w1") if tab_count == 5 else ("pane", "split", "--pane", LEAD)
    assert create[:4] == expected
    assert "--no-focus" in create
    rename = herdr.calls.index(("pane", "rename", HELPER, "乙（Claude 新任務）"))
    start = herdr.calls[-1]
    assert herdr.calls.index(start) > rename
    assert re.fullmatch("[a-z][a-z0-9_-]{0,31}", start[2])
    assert start[3:8] == ("--kind", "claude", "--pane", HELPER, "--")
    assert all(text in start[-1] for text in (str(brief), LEAD, "使用者授權", "acg msg send"))
    assert helpers.close(HELPER) == f"已關閉 {HELPER}"
    assert not helpers._state_path(HELPER).exists()


def test_idle_helpers_exclude_open_handoffs(herdr, monkeypatch):
    herdr.rows[HELPER] = {**pane(HELPER, kind="codex"), "agent_session": {"value": SESSION}}
    herdr.rows["w1:p3"] = pane("w1:p3", kind="codex")
    herdr.screens.update({HELPER: "› ", "w1:p3": "› "})
    monkeypatch.setattr(helpers.handoff, "load_all", lambda: [
        SimpleNamespace(state=helpers.handoff.OPEN, author=SESSION, session_name=""),
    ])

    listing = helpers.spawn("codex", prompt="task")
    assert "w1:p3" in listing
    assert HELPER not in listing
    assert not any(call[:2] in {("pane", "split"), ("agent", "start")} for call in herdr.calls)


def test_timeout_checks_running_agent_and_hooks_never_get_input(herdr):
    herdr.startup[:] = [1, '{"error":{"message":"timeout waiting for agent startup"}}']
    assert "已啟動" in helpers.spawn("codex", prompt="task")
    helpers.close(HELPER)
    herdr.screens[HELPER] = "Hooks need review"
    with pytest.raises(helpers.HelperError, match="Hooks need review"):
        helpers.spawn("codex", prompt="task two")
    assert not any(call[:2] in {("pane", "send-text"), ("pane", "send-keys")} for call in herdr.calls)
    assert HELPER in herdr.rows


def test_close_rejects_an_unowned_or_recreated_terminal(herdr):
    with pytest.raises(helpers.HelperError, match="不是 acg 建立"):
        helpers.close(LEAD)
    helpers.spawn("codex", prompt="task")
    herdr.rows[HELPER]["terminal_id"] = "different"
    with pytest.raises(helpers.HelperError, match="不是 acg 建立"):
        helpers.close(HELPER)
    assert not any(call[:2] == ("pane", "close") for call in herdr.calls)


def test_send_uses_messaging_draft_guard_and_preserves_helper_name(herdr, monkeypatch):
    helpers.spawn("codex", prompt="first")
    monkeypatch.setattr(messaging.time, "sleep", lambda _: None)
    herdr.screens[HELPER] = "› draft"
    with pytest.raises(messaging.MessagingError, match="草稿"):
        helpers.send(HELPER, "next")
    assert not any(call[:2] == ("pane", "send-text") for call in herdr.calls)
    herdr.screens[HELPER] = "› "
    assert "helper-a（Codex next）" in helpers.send(HELPER, "next")
    assert ("pane", "send-text", HELPER, "next") in herdr.calls
    assert ("pane", "send-keys", HELPER, "Enter") in herdr.calls


def test_worktree_scan_checks_foreground_cwd_and_path_boundary(herdr, tmp_path):
    worktree = tmp_path / "tree"
    worktree.mkdir()
    herdr.rows[LEAD]["cwd"] = str(tmp_path / "tree-other")
    herdr.rows[HELPER] = {**pane(HELPER), "foreground_cwd": str(worktree / "subdir")}
    assert helpers.worktree_panes(worktree) == [HELPER]


def quota(five_hour, weekly):
    now = int(datetime.now(UTC).timestamp())
    return {
        "recorded_at": now, "five_hour": {"used_percent": five_hour, "resets_at": now + 600},
        "weekly": {"used_percent": weekly, "resets_at": now + 1200},
    }


@pytest.mark.parametrize("old_id", [SESSION, ""])
@pytest.mark.parametrize("same_session", [True, False])
def test_switch_exits_before_resuming_and_checks_id(
    herdr, monkeypatch, tmp_path, old_id, same_session,
):
    old, new, third = (tmp_path / name for name in (".codex-old", ".codex-new", ".codex-third"))
    sqlite_home = tmp_path / "thread store"
    live = 7
    herdr.rows[HELPER] = {**pane(HELPER, kind="codex"), "agent_session": old_id}
    herdr.screens[HELPER] = "› "
    monkeypatch.setattr(helpers.time, "sleep", lambda _: None)
    monkeypatch.setattr(helpers.keepalive_runner, "codex_homes", lambda: [old, new, third])
    monkeypatch.setattr(helpers, "_limits", lambda: {
        old.name: quota(100, 30), new.name: quota(10, 7), third.name: quota(2, 80),
    })
    monkeypatch.setattr(helpers.pane_agents, "pane_pid", lambda *_: live)
    monkeypatch.setattr(helpers.pane_agents, "codex_env", lambda pid: ({
        "CODEX_HOME": str(old if pid == 7 else new), "CODEX_SQLITE_HOME": str(sqlite_home),
    } if pid else {}))
    monkeypatch.setattr(helpers, "pid_alive", lambda pid: pid == live)
    monkeypatch.setattr(helpers, "_process_info", lambda _: {
        "shell_pid": 1, "foreground_process_group_id": live or 1, "foreground_processes": [{"pid": live}],
    })
    typed = []
    keys = []
    sid = SESSION if same_session else "019bb8db-4d20-78ec-b186-898035edd754"

    def type_in_pane(peer, text, remote):
        nonlocal live
        assert peer.id == HELPER
        typed.append(text)
        if text == "/exit":
            assert live == 7
            live = 0
            herdr.screens[HELPER] = f"To continue this session, run codex resume {SESSION}"
        elif "command codex resume" in text:
            assert not live
            assert text == helpers.pane_agents.CODEX.resume_command(
                SESSION, home=str(new), sqlite_home=str(sqlite_home),
            )
            live = 8
            herdr.rows[HELPER]["agent_session"] = ""
            herdr.screens[HELPER] = "› "
        elif text == "/status":
            herdr.screens[HELPER] = "Overview\n←/→ tabs"

    def send_key(*args, **kwargs):
        assert args[:3] == ("pane", "send-keys", HELPER)
        keys.append(args[-1])
        if keys == ["Right", "Right"]:
            herdr.screens[HELPER] = f"Session: {sid}\n←/→ tabs"
        return 0, ""

    monkeypatch.setattr(messaging, "_type_herdr", type_in_pane)
    monkeypatch.setattr(messaging, "_herdr_run", send_key)
    with contextlib.nullcontext() if same_session else pytest.raises(helpers.HelperError, match="預期是"):
        result = helpers.switch_account(HELPER)
        assert SESSION in result
    assert typed == ["/exit", helpers.pane_agents.CODEX.resume_command(
        SESSION, home=str(new), sqlite_home=str(sqlite_home),
    ), "/status"]
    assert keys == ["Right", "Right", "Esc"]


def test_switch_requires_confirmed_available_alternate(herdr, monkeypatch, tmp_path):
    old, new = tmp_path / ".codex-old", tmp_path / ".codex-new"
    herdr.rows[HELPER] = pane(HELPER, kind="codex")
    herdr.screens[HELPER] = "■ You've hit your usage limit."
    monkeypatch.setattr(helpers.keepalive_runner, "codex_homes", lambda: [old, new])
    monkeypatch.setattr(helpers.pane_agents, "pane_pid", lambda *_: 7)
    monkeypatch.setattr(helpers.pane_agents, "codex_env", lambda _: {"CODEX_HOME": str(old)})
    monkeypatch.setattr(helpers, "_limits", lambda: {new.name: quota(12, 100)})
    with pytest.raises(helpers.HelperError, match="沒有記錄可用"):
        helpers.switch_account(HELPER)
    assert not any(call[:2] == ("pane", "send-text") for call in herdr.calls)


def test_cli_rejects_mixed_brief_and_prompt():
    assert run_agents_helper(["spawn", "codex", "--brief", "task.md", "--prompt", "task"]) == 1
    assert run_agents_helper(["switch-account", "--help"]) == 0
