import contextlib
import re
from datetime import UTC, datetime
from types import SimpleNamespace

import pane_fake
import pytest

from ai_config import agent_helpers as helpers
from ai_config import helper_watch, messaging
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
            case ("pane", "process-info"):
                payload = {"process_info": {}}
            case _:
                pytest.fail(f"unexpected herdr query: {args!r}")
        return {"result": payload}

    def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("agent", "start"):
            child["agent"] = args[4]
        return tuple(startup)

    pane_fake.route_driver_through_messaging(monkeypatch)
    monkeypatch.setenv("HERDR_PANE_ID", LEAD)
    monkeypatch.setenv("HERDR_SOCKET_PATH", str(tmp_path / "herdr.sock"))
    monkeypatch.setattr(helpers, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(helpers.paths, "SCRIPT_DIR", tmp_path)
    monkeypatch.setattr(helpers, "exclusive_lock", lambda _: contextlib.nullcontext(True))
    # 真的會開一支背景行程
    monkeypatch.setattr(helper_watch, "ensure_running", lambda: None)
    monkeypatch.setattr(helper_watch, "_changes", lambda cwd: "")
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


@pytest.mark.parametrize("wording", ["timeout waiting for agent startup", "timed out waiting for agent startup"])
def test_timeout_checks_running_agent_and_hooks_never_get_input(herdr, wording):
    """2026-12-11: herdr said "timed out", the check only knew "timeout", and every Claude spawn was closed."""
    herdr.startup[:] = [1, f'{{"error":{{"message":"{wording}"}}}}']
    assert "已啟動" in helpers.spawn("codex", prompt="task")
    helpers.close(HELPER)
    herdr.screens[HELPER] = "Hooks need review"
    with pytest.raises(helpers.HelperError, match="Hooks need review"):
        helpers.spawn("codex", prompt="task two")
    assert not any(call[:2] in {("pane", "send-text"), ("pane", "send-keys")} for call in herdr.calls)
    assert HELPER not in herdr.rows
    assert not helpers._state_path(HELPER).exists()


@pytest.mark.parametrize(("env", "account"), [({"CODEX_HOME": "/x/.codex-a"}, ".codex-a"), ({}, ".codex")])
def test_a_review_screen_names_the_account_and_the_hooks(herdr, monkeypatch, env, account):
    asked = []
    monkeypatch.setattr(helpers.pane_agents, "pane_pid", lambda *_: 42)
    monkeypatch.setattr(helpers.pane_agents, "_is_proc_available", lambda _: True)
    monkeypatch.setattr(helpers.pane_agents, "codex_env", lambda pid: env)
    monkeypatch.setattr(helpers.codex_hook_trust, "unapproved",
                        lambda home: asked.append(home.name) or ["外掛 tool@market（stop）"])
    herdr.screens[HELPER] = "Hooks need review"
    with pytest.raises(helpers.HelperError, match=re.escape(f"帳號 {account}）。待審：外掛 tool@market（stop）")):
        helpers.spawn("codex", prompt="task")
    assert asked == [account]


def test_a_review_screen_of_an_unknown_account_is_not_guessed(herdr, monkeypatch):
    monkeypatch.setattr(helpers.codex_hook_trust, "unapproved", lambda home: pytest.fail("猜了帳號"))
    herdr.screens[HELPER] = "Hooks need review"
    with pytest.raises(helpers.HelperError, match="hooks list"):
        helpers.spawn("codex", prompt="task")


@pytest.mark.parametrize("fail_enter", [False, True])
def test_spawn_tries_plain_prompt_after_encoding_refusal(herdr, monkeypatch, fail_enter):
    prompt = "這是 acg spawn 的測試。請只回覆 PONG,不要做其他事。"
    sleeps = []
    monkeypatch.setattr(messaging.time, "sleep", sleeps.append)

    def command(*args, **kwargs):
        herdr.calls.append(args)
        if args[:2] == ("agent", "start"):
            if "--" in args:
                return 1, '{"error":{"message":"agent arguments cannot be encoded safely for the target shell"}}'
            herdr.rows[HELPER]["agent"] = "agy"
            herdr.screens[HELPER] = "────────\n> \n────────"
        if args[:2] == ("pane", "send-keys") and fail_enter:
            return 1, "Enter failed"
        return 0, ""

    monkeypatch.setattr(messaging, "_herdr_run", command)
    if fail_enter:
        with pytest.raises(helpers.HelperError, match="Enter failed"):
            helpers.spawn("agy", prompt=prompt)
        assert HELPER not in herdr.rows
        assert not helpers._state_path(HELPER).exists()
    else:
        expected_title = prompt[:12].rstrip()
        assert f"helper-a（Antigravity {expected_title}）" in helpers.spawn("agy", prompt=prompt)
        assert herdr.rows[HELPER]["label"] == f"helper-a（Antigravity {expected_title}）"
    start, retry = [call for call in herdr.calls if call[:2] == ("agent", "start")]
    assert retry == start[:start.index("--")]
    sent = next(call for call in herdr.calls if call[:2] == ("pane", "send-text"))
    assert sent == ("pane", "send-text", HELPER, start[-1])
    assert sent[-1].endswith(prompt) and "[acg 訊息" not in sent[-1]
    assert herdr.calls.index(sent) < herdr.calls.index(("pane", "send-keys", HELPER, "Enter"))
    assert sleeps == [1.2]


@pytest.mark.parametrize("git_bash", [True, False])
@pytest.mark.parametrize("idle_shell", [True, False])
def test_spawn_types_the_command_when_herdr_does_not_know_an_idle_shell(herdr, monkeypatch, idle_shell, git_bash):
    """2026-12-23: herdr refused every Git Bash pane on Windows, so no helper ever started there."""
    clock = pane_fake.Clock()
    monkeypatch.setattr(helpers.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(helpers.time, "sleep", clock.sleep)
    monkeypatch.setattr(helpers.pane_driver, "shell_ready", lambda *_: idle_shell)
    monkeypatch.setattr(helpers.pane_driver, "git_bash_pane", lambda _: git_bash)
    query, renamed = messaging._herdr, []

    def answer(*args, **kwargs):
        if args[:2] == ("agent", "rename"):
            renamed.append(args[2:])
            return {"result": {}}
        if args[:2] == ("agent", "get") and not herdr.rows[args[2]].get("agent"):
            return {"error": {"code": "agent_not_found"}}
        return query(*args, **kwargs)

    def command(*args, **kwargs):
        herdr.calls.append(args)
        if args[:2] == ("agent", "start"):
            return 1, f'{{"error":{{"message":"agent target pane {HELPER} is not an available shell"}}}}'
        if args[:2] == ("pane", "send-text") and args[3] == "agy":
            herdr.rows[HELPER]["agent"] = "agy"
            herdr.screens[HELPER] = "────────\n> \n────────"
        return 0, ""

    monkeypatch.setattr(messaging, "_herdr", answer)
    monkeypatch.setattr(messaging, "_herdr_run", command)

    if not idle_shell:
        with pytest.raises(helpers.HelperError, match="not an available shell"):
            helpers.spawn("agy", prompt="task")
        assert not any(call[:2] == ("pane", "send-text") for call in herdr.calls)
        assert HELPER not in herdr.rows
        return
    assert "已啟動" in helpers.spawn("agy", prompt="task")
    typed = [call[3] for call in herdr.calls if call[:2] == ("pane", "send-text")]
    assert typed[0] == "agy" and len(typed) == 2 and typed[1].endswith("task")
    start = next(call for call in herdr.calls if call[:2] == ("agent", "start"))
    assert renamed == [(HELPER, start[2])]


@pytest.mark.parametrize("step", ["state", "rename", "start", "replacement"])
def test_failed_spawn_only_cleans_up_its_new_terminal(herdr, monkeypatch, step):
    if step == "state":
        original = helpers._write_text_atomic

        def failed_write(path, content):
            original(path, content)
            raise OSError("state failed")

        monkeypatch.setattr(helpers, "_write_text_atomic", failed_write)
    elif step == "rename":
        original = messaging._herdr

        def failed_rename(*args, **kwargs):
            if args[:2] == ("pane", "rename"):
                return {"error": {"message": "rename failed"}}
            return original(*args, **kwargs)

        monkeypatch.setattr(messaging, "_herdr", failed_rename)
    elif step == "start":
        herdr.startup[:] = [1, "start failed"]
    else:
        def replace_terminal(pane, terminal, kind, label, initial, **kwargs):
            herdr.rows[HELPER] = {**herdr.rows[HELPER], "terminal_id": "replacement"}
            raise helpers.HelperError("replacement failed")

        monkeypatch.setattr(helpers, "_start_helper", replace_terminal)
    with pytest.raises((helpers.HelperError, OSError), match=f"{step} failed"):
        helpers.spawn("agy", prompt="test")
    assert LEAD in herdr.rows
    assert (HELPER in herdr.rows) == (step == "replacement")
    assert not helpers._state_path(HELPER).exists()


def test_brief_file_stem_is_truncated_in_label(herdr, tmp_path):
    brief = tmp_path / "超過十二個中文字元的交辦檔名.md"
    brief.write_text("# 另一個標題\n", encoding="utf-8")
    expected_title = brief.stem[:12]
    assert f"helper-a（Claude {expected_title}）" in helpers.spawn("claude", brief=brief)
    assert str(brief) in herdr.calls[-1][-1]


def test_close_rejects_an_unowned_or_recreated_terminal(herdr):
    with pytest.raises(helpers.HelperError, match="不是 acg 建立"):
        helpers.close(LEAD)
    helpers.spawn("codex", prompt="task")
    herdr.rows[HELPER]["terminal_id"] = "different"
    with pytest.raises(helpers.HelperError, match="不是 acg 建立"):
        helpers.close(HELPER)
    assert not any(call[:2] == ("pane", "close") for call in herdr.calls)


def test_close_accepts_restored_terminal_with_original_managed_name(herdr):
    helpers.spawn("claude", prompt="task")
    start = next(call for call in herdr.calls if call[:2] == ("agent", "start"))
    row = herdr.rows[HELPER]
    row.update(terminal_id="restored-terminal", name=start[2])

    assert helpers.close(HELPER) == f"已關閉 {HELPER}"
    assert not helpers._state_path(HELPER).exists()


@pytest.mark.parametrize("running_elsewhere", [False, True])
def test_close_archives_verified_codex_only_after_pane_closes(herdr, tmp_path, monkeypatch, running_elsewhere):
    helpers.spawn("codex", prompt="task")
    herdr.rows[HELPER]["cwd"] = str(tmp_path)
    row = helpers.codex_archive.Rollout(tmp_path, tmp_path / "rollout.jsonl", SESSION, tmp_path)
    env = {"CODEX_SQLITE_HOME": str(tmp_path / "db")}
    calls = []

    def find(pid, cwd, hint):
        assert (pid, cwd, hint) == (81, str(tmp_path), "")
        assert HELPER in herdr.rows
        return row, env

    def archive(rollout, overrides):
        assert HELPER not in herdr.rows
        calls.append((rollout, overrides))

    monkeypatch.setattr(helpers.pane_agents, "pane_pid", lambda *_: 81)
    monkeypatch.setattr(
        helpers.pane_driver, "foreground", lambda pane_id, pid: (pane_id, pid) == (HELPER, 81),
    )
    monkeypatch.setattr(helpers.codex_archive, "pane_rollout", find)
    monkeypatch.setattr(helpers.codex_archive, "in_use", lambda _: running_elsewhere)
    monkeypatch.setattr(helpers.codex_archive, "archive", archive)
    monkeypatch.setattr(helpers, "pid_alive", lambda _: False)
    result = helpers.close(HELPER)
    assert result.startswith(f"已關閉 {HELPER}")
    assert not any(call[:2] == ("pane", "send-keys") for call in herdr.calls)
    assert calls == ([] if running_elsewhere else [(row, env)])


def test_send_uses_messaging_draft_guard_and_preserves_helper_name(herdr, monkeypatch):
    helpers.spawn("codex", prompt="first")
    monkeypatch.setattr(messaging.time, "sleep", lambda _: None)
    herdr.screens[HELPER] = "› draft"
    with pytest.raises(helpers.HelperError, match="草稿"):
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


@pytest.mark.parametrize("hint", [SESSION, "", "019bb8db-4d20-78ec-b186-898035edd700"])
@pytest.mark.parametrize("same_session", [True, False])
def test_switch_exits_before_resuming_and_checks_id(monkeypatch, tmp_path, hint, same_session):
    from ai_config import autoupdate

    monkeypatch.setattr(autoupdate, "state_dir", lambda: tmp_path / "state")
    fake = pane_fake.install(monkeypatch)
    monkeypatch.setattr(helpers, "pid_alive", fake.alive)
    old, new, third = (tmp_path / name for name in (".codex-old", ".codex-new", ".codex-third"))
    sqlite_home = tmp_path / "thread store"
    monkeypatch.setattr(helpers.keepalive_runner, "codex_homes", lambda: [old, new, third])
    monkeypatch.setattr(helpers, "_limits", lambda: {
        old.name: quota(100, 30), new.name: quota(10, 7), third.name: quota(2, 80),
    })
    # herdr 的值(對、空、別格的)都不影響:身分只看 /status 與退出時印出的 id
    pane = fake.add(
        HELPER, kind="codex", real=SESSION, session=hint,
        env={"CODEX_HOME": str(old), "CODEX_SQLITE_HOME": str(sqlite_home)},
    )
    target = helpers.pane_agents.CODEX.resume_command(SESSION, home=str(new), sqlite_home=str(sqlite_home))

    def submit(row, line):
        if line == target and not same_session:
            pane_fake.default_submit(fake, row, line)
            row.real = "019bb8db-4d20-78ec-b186-898035edd754"   # 接回後 /status 顯示別段
            return True
        return False

    fake.on_submit = submit
    with contextlib.nullcontext() if same_session else pytest.raises(helpers.HelperError, match="預期是"):
        result = helpers.switch_account(HELPER)
        assert SESSION in result
    assert fake.typed_lines(HELPER) == ["/status", "/exit", target, "/status"]
    assert [key for _p, key in fake.keys if key != "Enter"] == ["Right", "Right", "Esc"] * 2
    # 新帳號的 Codex 還在窗格裡(只是對話不對):不再用原帳號接一次,窗格也沒有變成空 shell
    assert pane.kind == "codex"
    assert pane.env["CODEX_HOME"] == str(new)


def test_switch_requires_confirmed_available_alternate(herdr, monkeypatch, tmp_path):
    old, new = tmp_path / ".codex-old", tmp_path / ".codex-new"
    herdr.rows[HELPER] = pane(HELPER, kind="codex")
    herdr.screens[HELPER] = "■ You've hit your usage limit."
    monkeypatch.setattr(helpers.keepalive_runner, "codex_homes", lambda: [old, new])
    monkeypatch.setattr(helpers.pane_agents, "pane_pid", lambda *_: 7)
    monkeypatch.setattr(helpers.pane_agents, "codex_env", lambda _: {"CODEX_HOME": str(old)})
    monkeypatch.setattr(helpers, "_limits", lambda: {new.name: quota(12, 100)})
    # 這裡測的是額度判斷:沒有 /proc 的平台(macOS、Windows)會更早以讀不到環境拒絕
    monkeypatch.setattr(helpers.pane_agents, "_is_proc_available", lambda root: True)
    with pytest.raises(helpers.HelperError, match="沒有記錄可用"):
        helpers.switch_account(HELPER)
    assert not any(call[:2] == ("pane", "send-text") for call in herdr.calls)


def test_cli_rejects_mixed_brief_and_prompt():
    assert run_agents_helper(["spawn", "codex", "--brief", "task.md", "--prompt", "task"]) == 1
    assert run_agents_helper(["switch-account", "--help"]) == 0


def test_remove_worktree_refuses_while_a_pane_sits_in_it(monkeypatch, tmp_path):
    """A pane left in a deleted worktree breaks its hooks and cannot be restored."""
    import pytest

    from ai_config import agent_helpers

    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(agent_helpers.shutil, "which", lambda name: "/bin/herdr")
    monkeypatch.setattr(agent_helpers, "worktree_panes", lambda root: ["w1:p9"])
    ran = []
    monkeypatch.setattr(agent_helpers.subprocess, "run", lambda *a, **k: ran.append(a))
    with pytest.raises(agent_helpers.HelperError, match="w1:p9"):
        agent_helpers.remove_worktree(worktree)
    assert not ran


def test_remove_worktree_force_survives_the_global_flag_strip(monkeypatch, tmp_path):
    """cli_dispatch strips --force before routing; remove-worktree must still see it."""
    from ai_config import agent_helpers, cli_dispatch

    worktree = tmp_path / "wt"
    worktree.mkdir()
    seen = {}
    monkeypatch.setattr(
        agent_helpers, "remove_worktree",
        lambda worktree, force=False: seen.update(force=force) or "ok",
    )
    from ai_config import console

    # --force 會打開全域旗標;不還原的話後面的確認提示測試全部被跳過
    monkeypatch.setattr(console, "_FORCE", console.forced())
    try:
        cli_dispatch.main(["agents", "remove-worktree", str(worktree), "--force"], lambda: None)
    finally:
        console.set_force(False)
    assert seen == {"force": True}


def test_idle_helpers_do_not_match_empty_author_or_empty_name(herdr, monkeypatch):
    herdr.rows["w1:p3"] = pane("w1:p3", kind="codex")
    herdr.screens["w1:p3"] = "› "
    monkeypatch.setattr(helpers.handoff, "load_all", lambda: [
        SimpleNamespace(state=helpers.handoff.OPEN, author="", session_name=""),
    ])

    listing = helpers.spawn("codex", prompt="task")
    assert "w1:p3" in listing
    assert not any(call[:2] in {("pane", "split"), ("agent", "start")} for call in herdr.calls)


def test_idle_helpers_skip_stale_helpers(herdr, monkeypatch):
    herdr.rows[HELPER] = pane(HELPER, kind="codex")
    herdr.rows["w1:p3"] = pane("w1:p3", kind="codex")
    herdr.screens.update({HELPER: "› ", "w1:p3": "› "})
    pids = {HELPER: 101, "w1:p3": 202}
    monkeypatch.setattr(helpers.pane_agents, "pane_pid", lambda p, k: pids.get(p))
    monkeypatch.setattr(helpers.pane_agents, "pane_stale", lambda k, pid: pid == 101)

    listing = helpers.spawn("codex", prompt="task")
    assert "w1:p3" in listing
    assert HELPER not in listing

    # When the only idle helper is stale, spawn a fresh one instead of reusing it.
    del herdr.rows["w1:p3"]
    herdr.calls.clear()
    # Clean HELPER so FakeHerdr can allocate a fresh pane id if needed
    herdr.rows["w1:p4"] = herdr.rows.pop(HELPER)
    herdr.rows["w1:p4"]["pane_id"] = "w1:p4"
    herdr.screens["w1:p4"] = "› "
    pids["w1:p4"] = 101
    result = helpers.spawn("codex", prompt="task")
    assert "w1:p4" not in result
    assert any(call[:2] == ("agent", "start") for call in herdr.calls)


@pytest.mark.parametrize(("kind", "flag"), [("agy", ["-i"]), ("claude", []), ("codex", [])])
def test_the_first_prompt_reaches_each_agent_the_way_it_takes_one(herdr, kind, flag):
    """2026-12-14: agy 1.5.30 refuses a bare prompt argument, exits, and every agy spawn timed out."""
    helpers.spawn(kind, prompt="task")
    start = next(call for call in herdr.calls if call[:2] == ("agent", "start"))
    after = list(start[start.index("--") + 1:])
    assert after[:-1] == flag and after[-1].endswith(" task")


@pytest.mark.parametrize(("kind", "expected"), [
    ("codex", ("-m", "test-1.2", "-c", "model_reasoning_effort=high")),
    ("claude", ("--model", "test-1.2", "--effort", "high")),
])
def test_spawn_options(herdr, kind, expected, monkeypatch, tmp_path):
    home = tmp_path / "selected"
    monkeypatch.setattr(helpers, "_best_home", lambda *_: home)
    monkeypatch.setattr(helpers, "_prepare_codex_shell", lambda *args: None)

    assert run_agents_helper(["spawn", kind, "--model", "test-1.2", "--effort", "high"]) == 0
    start = next(call for call in herdr.calls if call[:2] == ("agent", "start"))
    assert start[8:-1] == expected
    if kind == "codex":
        split = next(call for call in herdr.calls if call[:2] == ("pane", "split"))
        assert f"CODEX_HOME={home}" in split
    for bad in ("-v", "a b", "a;id", "$(id)", "", "a\n"):
        with pytest.raises(ValueError):
            helpers.spawn(kind, model=bad)
        with pytest.raises(ValueError):
            helpers.spawn(kind, effort=bad)
    with pytest.raises(ValueError, match="agy"):
        helpers.spawn("agy", effort="high")


@pytest.mark.parametrize("delay", [0, 15])
def test_git_bash_waits_only_until_idle(herdr, monkeypatch, delay):
    clock = pane_fake.Clock()
    start = clock.monotonic()
    monkeypatch.setattr(helpers.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(helpers.time, "sleep", clock.sleep)
    driver = helpers.pane_driver
    monkeypatch.setattr(driver, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(driver, "process_info", lambda _: {"shell_pid": 50})
    monkeypatch.setattr(driver.processes, "executable_path", lambda _: r"C:\Program Files\Git\bin\bash.exe")
    monkeypatch.setattr(helpers.pane_driver, "shell_ready", lambda *_: clock.monotonic() >= start + delay)
    herdr.startup[:] = [1, "is not an available shell"]

    def typed(pane, command, *args, **kwargs):
        assert delay <= clock.monotonic() - start < delay + 1
        assert command.endswith("codex -m test -c model_reasoning_effort=high")
        raise StopIteration

    monkeypatch.setattr(helpers.pane_driver, "type_into_shell", typed)
    with pytest.raises(StopIteration):
        helpers._start_helper(HELPER, "term", "codex", "label", "task",
                              options=("-m", "test", "-c", "model_reasoning_effort=high"))


def test_busy_git_bash_never_types(herdr, monkeypatch):
    clock = pane_fake.Clock()
    start = clock.monotonic()
    monkeypatch.setattr(helpers.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(helpers.time, "sleep", clock.sleep)
    monkeypatch.setattr(helpers.pane_driver, "git_bash_pane", lambda _: True, raising=False)
    monkeypatch.setattr(helpers.pane_driver, "shell_ready", lambda *_: False)
    herdr.startup[:] = [1, "is not an available shell"]
    with pytest.raises(helpers.HelperError, match="not an available shell"):
        helpers.spawn("codex")
    assert 30 <= clock.monotonic() - start <= 31
    assert not any(call[:2] == ("pane", "send-text") for call in herdr.calls)
