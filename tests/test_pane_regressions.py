"""Regressions found by the three-model review of the pane-typing flows.

Each test drives a public entry point (restart, switch-account, handoff
restart, acg msg, the Codex pane resolver) against `pane_fake`, a herdr
answered at the subprocess boundary, and asserts on what reached the pane.
"""

import contextlib
import json
import subprocess
import threading
from pathlib import Path

import pane_fake
import pytest

from ai_config import (
    agent_helpers,
    agents_restart,
    handoff_restart,
    keepalive_runner,
    messaging,
    nightly,
    pane_agents,
    pane_driver,
)

TA = "01a25546-1a22-7222-82c9-0d01f4b09787"
TB = "01a25546-1eed-7980-add7-5eeef0a97a3d"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pane_fake.FakeHerdr:
    from ai_config import autoupdate, shared_hooks

    monkeypatch.setattr(autoupdate, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(shared_hooks, "_log", lambda *a, **k: None)
    herdr = pane_fake.install(monkeypatch)
    monkeypatch.setattr(agent_helpers, "pid_alive", herdr.alive, raising=False)
    return herdr


def _resumes(fake: pane_fake.FakeHerdr, pane: str) -> list[str]:
    return [
        line for line in fake.typed_lines(pane)
        if line.startswith(("claude ", "agy ")) or "codex resume" in line
    ]


# ─── 1. retry path typed /exit into a blocked agent ─────────────


def test_retry_never_types_exit_into_a_blocked_agent(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p2", kind="claude", real="s1", session="s1")
    fake.resume_status = "blocked"

    outcome = agents_restart.restart_pane("w1:p2")

    assert outcome.status == "failed"
    assert fake.typed_lines("w1:p2").count("/exit") == 1


# ─── 2. "no agent" vs "herdr did not answer"; shell readiness fails closed ──


def test_unreachable_herdr_is_not_an_exited_agent(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p2", kind="claude", real="s1", session="s1")

    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line == "/exit":
            # 程式還在跑，只是 herdr 暫時查不到
            fake.queries_down = True
            return True
        return False

    fake.on_submit = submit
    outcome = agents_restart.restart_pane("w1:p2")

    assert outcome.status == "failed"
    assert _resumes(fake, "w1:p2") == []


def test_shell_readiness_fails_closed_without_process_info(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p2", kind="claude", real="s1", session="s1")

    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line == "/exit":
            # herdr 先放掉 agent,但行程還在前景;process-info 又讀不到
            pane.registered = False
            fake.process_info_down = True
            return True
        return False

    fake.on_submit = submit
    outcome = agents_restart.restart_pane("w1:p2")

    assert outcome.status == "failed"
    assert _resumes(fake, "w1:p2") == []


def test_resume_is_never_typed_twice_into_a_booting_agent(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p2", kind="claude", real="s1", session="s1")

    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line.startswith("claude -r"):
            pane_fake.default_submit(fake, pane, line)
            # 新的 claude 已在前景，herdr 還沒認出它
            pane.registered = False
            return True
        return False

    fake.on_submit = submit
    outcome = agents_restart.restart_pane("w1:p2")

    assert outcome.status == "failed"
    assert len(_resumes(fake, "w1:p2")) == 1


# ─── 3. one lock per pane across every writer ──────────────────


def test_a_message_cannot_interleave_with_a_restart(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p2", kind="claude", real="s1", session="s1")
    results: list[str] = []

    def other_writer() -> None:
        peer = messaging.Peer("claude", "w1:p2", "lead", "herdr", "", "idle", via="herdr")
        try:
            messaging.send_herdr(peer, "hello from msg", tag="", wait=0)
            results.append("sent")
        except Exception as exc:  # noqa: BLE001 - any refusal is fine, typing is not
            results.append(type(exc).__name__)

    def submit(pane: pane_fake.Pane, line: str) -> bool:
        if line == "/exit" and not results:
            worker = threading.Thread(target=other_writer)
            worker.start()
            worker.join()
        return False

    fake.on_submit = submit
    agents_restart.restart_pane("w1:p2")

    assert results and results != ["sent"]
    assert all("hello from msg" not in text for _pane, text in fake.typed)


# ─── 4. Codex thread identity ──────────────────────────────────


def test_codex_restart_resumes_the_pane_own_thread_not_herdr_hint(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # herdr 把 B 的 thread 串到 A;兩格同目錄,rollout cwd 驗證分不出來(t2)
    fake.add("w1:pA", kind="codex", real=TA, session=TB, cwd="/work")
    fake.add("w1:pB", kind="codex", real=TB, session=TB, cwd="/work")
    monkeypatch.setattr(
        pane_agents, "verify_codex_session_cwd", lambda *a, **k: (True, "/work", "/work"),
    )

    agents_restart.restart_pane("w1:pA")

    resumes = _resumes(fake, "w1:pA")
    assert resumes, fake.typed_lines("w1:pA")
    assert all(TB not in line for line in resumes)
    assert TA in resumes[0]


def test_resolve_codex_pane_never_picks_a_working_pane_in_another_repo(
    fake: pane_fake.FakeHerdr, tmp_path: Path,
) -> None:
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()
    fake.add("w1:p1", kind="codex", status="working", cwd=str(repo_a))
    fake.add("w1:p2", kind="codex", status="idle", cwd=str(repo_b))

    got = pane_agents.resolve_codex_pane(TB, fallback_pane="w1:p2", cwd=repo_b)

    assert got != "w1:p1"


def test_resolve_codex_pane_does_not_trust_a_stale_resume_cmdline(
    fake: pane_fake.FakeHerdr, tmp_path: Path,
) -> None:
    # A 以 `codex resume TA` 開，之後 /new 換了對話;TA 現在在 B 裡跑工具
    fake.add("w1:pA", kind="codex", status="idle", cwd=str(tmp_path), cmdline=TA, real=TB)
    fake.add("w1:pB", kind="codex", status="working", cwd=str(tmp_path), real=TA)

    assert pane_agents.resolve_codex_pane(TA, fallback_pane="w1:pA", cwd=tmp_path) == "w1:pB"


def test_codex_status_parse_joins_a_session_id_wrapped_in_a_narrow_pane() -> None:
    # 實測:窄窗格裡 /status 會把 UUID 折成好幾行
    screen = (
        "  ChatGPT workspace:\n"
        "              0000aaaa-0000-4\n"
        "              000-0000-000000\n"
        "              00aaaa\n"
        "  Session:\n"
        "              01a25546-1eed-7\n"
        "              980-add7-5eeef0\n"
        "              a97a3d\n"
        "  ←→ ↑/↓/j/k c all u esc\n"
    )
    assert pane_agents.parse_codex_status_session(screen) == TB


# ─── 5. switch-account never leaves a bare shell ───────────────


@pytest.fixture
def two_accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> "tuple[Path, Path, Path]":
    old, new, sqlite = tmp_path / ".codex-a", tmp_path / ".codex-b", tmp_path / ".codex"
    for home in (old, new, sqlite):
        home.mkdir()
    monkeypatch.setattr(keepalive_runner, "codex_homes", lambda: [old, new])
    monkeypatch.setattr(agent_helpers, "_best_home", lambda homes, limits: homes[0] if homes else None)
    monkeypatch.setattr(agent_helpers, "_limits", dict)
    return old, new, sqlite


def test_switch_account_resumes_the_pane_own_thread_when_herdr_hint_is_wrong(
    fake: pane_fake.FakeHerdr, two_accounts: "tuple[Path, Path, Path]",
) -> None:
    old, new, sqlite = two_accounts
    pane = fake.add(
        "w1:pA", kind="codex", real=TA, session=TB,
        env={"CODEX_HOME": str(old), "CODEX_SQLITE_HOME": str(sqlite)},
    )

    # 成功或失敗都可以，重點是窗格最後的狀態
    with contextlib.suppress(Exception):
        agent_helpers.switch_account("w1:pA", home=new.name)

    assert pane.kind == "codex", fake.typed_lines("w1:pA")
    assert pane.real == TA
    assert pane.env.get("CODEX_HOME") == str(new)


def test_switch_account_reattaches_under_the_old_account_when_the_new_one_fails(
    fake: pane_fake.FakeHerdr, two_accounts: "tuple[Path, Path, Path]",
) -> None:
    old, new, sqlite = two_accounts
    pane = fake.add(
        "w1:pA", kind="codex", real=TA, session=TA,
        env={"CODEX_HOME": str(old), "CODEX_SQLITE_HOME": str(sqlite)},
    )

    def submit(target: pane_fake.Pane, line: str) -> bool:
        # 新帳號的 codex 一啟動就結束(例如登入失效)
        # shell 引號依平台而不同(Windows 路徑會被單引號包住),只認路徑本身
        return "CODEX_HOME=" in line and str(new) in line

    fake.on_submit = submit
    with pytest.raises(Exception):  # noqa: B017 - which error is not the point
        agent_helpers.switch_account("w1:pA", home=new.name)

    assert pane.kind == "codex", fake.typed_lines("w1:pA")
    assert pane.real == TA
    assert pane.env.get("CODEX_HOME") == str(old)


def test_switch_account_accepts_the_default_codex_home(
    fake: pane_fake.FakeHerdr, two_accounts: "tuple[Path, Path, Path]", monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import paths

    old, new, _sqlite = two_accounts
    monkeypatch.setattr(paths, "CODEX_HOME", old)
    pane = fake.add("w1:pA", kind="codex", real=TA, session=TA, env={})

    agent_helpers.switch_account("w1:pA", home=new.name)

    assert pane.kind == "codex" and pane.real == TA
    assert pane.env.get("CODEX_HOME") == str(new)


# ─── 6. handoff restart adopted whatever thread it found later ─


def test_handoff_restart_never_adopts_an_unknown_codex_thread(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 排程時沒有 thread id;等這一輪結束時窗格已經換成別段對話
    fake.add("w1:p2", kind="codex", real=TB)
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda *a: None)

    handoff_restart.run_detached(["w1:p2", "__codex_status__", "my-thread"])

    assert "/new" not in fake.typed_lines("w1:p2")


def test_handoff_schedule_refuses_a_codex_pane_without_its_thread_id(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p2", kind="codex", real=TA)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p2")
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda *a: None)
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **k: pytest.fail("must not start the background half"),
    )

    with pytest.raises(Exception):  # noqa: B017 - refusing is the point
        handoff_restart.schedule("my-thread")


# ─── 7. no /proc: refuse instead of guessing ───────────────────


def test_restart_refuses_where_there_is_no_proc(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p2", kind="claude", real="s1", session="s1", bridge="b1")
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(pane_agents, "pane_pid", lambda *a, **k: None)

    outcome = agents_restart.restart_pane("w1:p2")

    assert outcome.status == "skipped"
    assert fake.typed == []


# ─── 8. how text reaches herdr ─────────────────────────────────


def test_send_text_passes_text_starting_with_a_dash_as_one_literal_argument(
    fake: pane_fake.FakeHerdr,
) -> None:
    # 實測 herdr 0.9.5:send-text 把後面的參數用空白接起來照打，`--` 也會被打出來;
    # 以 - 開頭的文字不會被當成選項。所以文字必須是最後一個、唯一一個參數，不加 `--`
    fake.add("w1:p2", kind="claude", real="s1", session="s1")
    peer = messaging.Peer("claude", "w1:p2", "lead", "herdr", "", "idle", via="herdr")

    messaging.send_herdr(peer, "-x --help", tag="", wait=0)

    sends = [argv for argv in fake.argv if argv[1:3] == ["pane", "send-text"]]
    assert sends == [[pane_fake.BINARY, "pane", "send-text", "w1:p2", "-x --help"]]


# ─── 9. nightly kills restart between /exit and resume ─────────


def test_nightly_timeout_outlasts_the_restart_budget() -> None:
    assert agents_restart.RESTART_BUDGET >= agents_restart.WORST_CASE_PER_PANE
    assert nightly._RESTART_TIMEOUT >= agents_restart.RESTART_BUDGET + 60


def test_restart_panes_does_not_start_a_pane_it_cannot_finish(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    worst = agents_restart.WORST_CASE_PER_PANE
    started: list[str] = []

    def restart(pane: str, **_kw) -> agents_restart.RestartOutcome:
        started.append(pane)
        fake.clock.sleep(worst * 0.75)
        return agents_restart.RestartOutcome(pane, "claude", "restarted", "")

    monkeypatch.setattr(agents_restart, "restart_pane", restart)
    outcomes = agents_restart.restart_panes(["a", "b", "c"], budget=worst * 2)

    assert started == ["a", "b"]
    assert [o.status for o in outcomes] == ["restarted", "restarted", "skipped"]


# ─── round 2 (second review) ───────────────────────────────────

TC = "01a25547-8a33-7053-b56e-e10c302d1c9c"


def test_an_older_exit_hint_scrolling_away_is_not_a_new_one(fake: pane_fake.FakeHerdr) -> None:
    # 視窗只留最近幾行:/exit 時最舊的提示被捲掉,新的還沒印出來
    pane = fake.add(
        "w1:p2", kind="codex", real=TC,
        recent=["To reconnect, run:", f"  codex resume {TA}", "To reconnect, run:", f"  codex resume {TB}"],
    )

    def submit(target: pane_fake.Pane, line: str) -> bool:
        if line == "/exit":
            fake.dead.add(target.pid)
            target.kind, target.status = None, ""
            target.recent = target.recent[2:]
            return True
        return False

    fake.on_submit = submit
    agents_restart.restart_pane("w1:p2")

    resumes = _resumes(fake, "w1:p2")
    assert resumes and all(TB not in line for line in resumes)
    assert TC in resumes[0]
    assert pane.real == TC


def test_the_status_probe_ignores_a_session_line_in_the_transcript_above(
    fake: pane_fake.FakeHerdr,
) -> None:
    pane = fake.add("w1:p3", kind="codex", real=TB, scrollback=f"• earlier output\n  Session: {TA}\n")

    assert pane_driver.codex_status_session("w1:p3", pane.pid) == TB
    assert [key for _p, key in fake.keys].count("Right") == 2


def test_the_status_probe_sends_no_keys_when_status_never_opens(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p3", kind="codex", real=TB)
    fake.on_submit = lambda target, line: line == "/status"   # 沒打開

    with pytest.raises(pane_driver.PaneError):
        pane_driver.codex_status_session("w1:p3", pane.pid)
    assert [key for _p, key in fake.keys] == ["Enter"]


def test_handoff_waits_out_a_new_picker_that_renders_late(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda *a: None)
    pane = fake.add("w1:p2", kind="codex", real=TA)
    picker = (
        "  Where should the new conversation run?\n"
        "› 1. Use current Git worktree\n  2. Create new Git worktree\n  enter select · esc back\n"
    )
    reads = {"n": 0}

    def late_picker(target: pane_fake.Pane) -> str:
        reads["n"] += 1
        if reads["n"] == 1:
            target.screen_override = None
            text = fake.screen(target)
            target.screen_override = late_picker
            return text
        return picker

    def submit(target: pane_fake.Pane, line: str) -> bool:
        if line == "/new":
            target.screen_override = late_picker
            return True
        if line == "" and target.screen_override is not None:
            target.screen_override = None
            target.real = TB
            return True
        return False

    fake.on_submit = submit
    handoff_restart.restart("w1:p2", TA, "t")

    assert fake.typed_lines("w1:p2")[-1] == pane_agents.CODEX.pickup_text("t")
    assert pane.real == TB


def test_the_pane_lock_refuses_when_the_herdr_socket_is_unknown(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HERDR_SOCKET_PATH")
    monkeypatch.setattr(pane_driver, "socket", lambda: "")
    with pytest.raises(pane_driver.HerdrUnavailable), pane_driver.pane_lock("w1:p1"):
        pass


def test_a_nested_pane_lock_does_not_ask_for_the_socket_again(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = iter(["/run/a.sock", "/run/b.sock"])
    monkeypatch.setattr(pane_driver, "socket", lambda: next(answers))
    with pane_driver.pane_lock("w1:p1"), pane_driver.pane_lock("w1:p1"):
        pass
    assert next(answers) == "/run/b.sock"


def test_two_herdr_sessions_do_not_share_a_schedule_claim(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane_driver.claim_schedule("w1:p1")
    monkeypatch.setenv("HERDR_SOCKET_PATH", "/run/other.sock")
    pane_driver.claim_schedule("w1:p1")


def test_resolve_codex_pane_returns_nothing_on_a_tie_even_with_a_matching_cmdline(
    fake: pane_fake.FakeHerdr, tmp_path: Path,
) -> None:
    fake.add("w1:pA", kind="codex", status="working", cwd=str(tmp_path), cmdline=TA, real=TB)
    fake.add("w1:pB", kind="codex", status="working", cwd=str(tmp_path), real=TA)

    assert pane_agents.resolve_codex_pane(TA, fallback_pane="w1:pB", cwd=tmp_path) == ""


def _on_lock(monkeypatch: pytest.MonkeyPatch, change) -> None:
    """Run `change` once, right before the restart takes the pane lock."""
    real_lock = pane_driver.pane_lock
    done = {"n": 0}

    def lock(pane: str, **kwargs):
        if not done["n"]:
            done["n"] = 1
            change()
        return real_lock(pane, **kwargs)

    monkeypatch.setattr(pane_driver, "pane_lock", lock)


def test_restart_rereads_remote_control_inside_the_lock(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane = fake.add("w1:p2", kind="claude", real="s1", session="s1")
    _on_lock(monkeypatch, lambda: setattr(pane, "bridge", "b1"))

    agents_restart.restart_pane("w1:p2")

    assert _resumes(fake, "w1:p2") == ["claude -r s1 --rc"]


def test_a_draft_that_appears_before_the_lock_is_skipped_not_failed(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane = fake.add("w1:p2", kind="claude", real="s1", session="s1")
    _on_lock(monkeypatch, lambda: setattr(pane, "draft", "typing"))

    outcome = agents_restart.restart_pane("w1:p2")

    assert outcome.status == "skipped"
    assert fake.typed == []
    assert "w1:p2" not in agents_restart.failures()


def test_restart_never_types_the_resume_into_a_reused_pane_id(fake: pane_fake.FakeHerdr) -> None:
    fake.add("w1:p2", kind="claude", real="s1", session="s1")

    def submit(target: pane_fake.Pane, line: str) -> bool:
        if line == "/exit":
            pane_fake.default_submit(fake, target, line)
            target.terminal = "term_reused"   # 窗格關掉後同一個 id 給了新終端
            return True
        return False

    fake.on_submit = submit
    agents_restart.restart_pane("w1:p2")

    assert _resumes(fake, "w1:p2") == []


def test_no_self_restart_is_scheduled_without_proc(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p1", kind="claude", real="s1", session="s1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not schedule"))

    assert agents_restart.restart_pane("w1:p1").status == "skipped"


def test_codex_handoff_and_rename_are_not_scheduled_without_proc(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import session_naming

    fake.add("w1:p2", kind="codex", status="working", real=TA)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p2")
    monkeypatch.setenv("CODEX_THREAD_ID", TA)
    monkeypatch.setattr(pane_agents, "resolve_codex_pane", lambda thread, fallback_pane="": "w1:p2")
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    monkeypatch.setattr(pane_agents, "pane_pid", lambda *a, **k: None)
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda *a: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not schedule"))

    with pytest.raises(pane_driver.PaneError):
        handoff_restart.schedule("t")
    with pytest.raises(pane_driver.PaneError, match="/proc"):
        session_naming.schedule("worker")


def test_rename_renames_the_pane_under_the_lock(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import session_naming

    fake.add("w1:p9", kind="agy", real="c1")
    held_at_rename: list = []
    real_call = pane_driver.call

    def call(*args, **kwargs):
        if args[:2] == ("agent", "rename"):
            held_at_rename.append(bool(pane_driver._held.__dict__.get("names")))
        return real_call(*args, **kwargs)

    monkeypatch.setattr(pane_driver, "call", call)
    session_naming.rename_now("w1:p9", "c1", "reviewer")

    assert held_at_rename == [True]


def test_switch_account_accepts_a_resumed_codex_that_reports_done(
    fake: pane_fake.FakeHerdr, two_accounts: "tuple[Path, Path, Path]",
) -> None:
    old, new, sqlite = two_accounts
    pane = fake.add(
        "w1:pA", kind="codex", real=TA,
        env={"CODEX_HOME": str(old), "CODEX_SQLITE_HOME": str(sqlite)},
    )
    fake.resume_status = "done"

    agent_helpers.switch_account("w1:pA", home=new.name)

    assert pane.kind == "codex" and pane.env.get("CODEX_HOME") == str(new)


# ─── pickup on an old binary: relaunch the new one instead of /clear ──

def _stale(monkeypatch: pytest.MonkeyPatch, value: "bool | None") -> None:
    monkeypatch.setattr(pane_agents, "pane_stale", lambda kind, pid, **_kw: value)
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda *a: None)
    from ai_config import rc_autostart

    monkeypatch.setattr(rc_autostart, "enabled", lambda: False)


def test_a_stale_claude_is_relaunched_named_and_picks_up(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-12-11: /clear kept the old binary; the pickup should run on the new one."""
    _stale(monkeypatch, True)
    pane = fake.add("w1:p2", kind="claude", real="s1", session="s1", name="acg 下一版")

    handoff_restart.restart("w1:p2", "s1", "")

    lines = fake.typed_lines("w1:p2")
    assert lines[-4:] == ["/exit", "claude", "/rename acg 下一版", "/acg:pickup"]
    assert "/clear" not in lines
    assert pane.real == fake.fresh_session


@pytest.mark.parametrize(("record", "renamed"), [
    ({"name": "shop-main", "nameSource": "user"}, ["/rename shop-main"]),
    ({"name": "shop-main"}, ["/rename shop-main"]),             # 舊版 Claude 不記來源
    ({"name": "首頁改版收尾", "nameSource": "auto"}, []),    # Claude 自己取的標題
    ({"name": "shop-4f", "cwd": "/home/u/shop"}, []),    # 目錄加短碼的預設名稱
    ({}, []),
])
def test_a_relaunch_with_a_thread_keeps_the_sessions_own_name(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch, record: dict, renamed: list,
) -> None:
    """2026-12-22: two long-lived sessions came back named after the thread they picked up."""
    _stale(monkeypatch, True)
    monkeypatch.setattr(pane_agents, "claude_session_record", lambda pid, **_kw: record)
    fake.add("w1:p2", kind="claude", real="s1", session="s1")

    handoff_restart.restart("w1:p2", "s1", "一條線")

    lines = fake.typed_lines("w1:p2")
    assert lines[-(2 + len(renamed)):] == ["claude", *renamed, "/acg:pickup '一條線'"]


def test_a_stale_codex_is_relaunched_on_its_own_account(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stale(monkeypatch, True)
    fake.add("w1:p2", kind="codex", real=TA, env={"CODEX_HOME": "/h/.codex-csl"})

    handoff_restart.restart("w1:p2", TA, "線")

    lines = fake.typed_lines("w1:p2")
    assert "CODEX_HOME=/h/.codex-csl command codex" in lines
    assert lines[-1] == pane_agents.CODEX.pickup_text("線")
    assert "/new" not in lines


@pytest.mark.parametrize("stale", [False, None])
def test_a_current_or_unknown_binary_keeps_the_clear(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch, stale: "bool | None",
) -> None:
    _stale(monkeypatch, stale)
    fake.add("w1:p2", kind="claude", real="s1", session="s1", name="n")

    handoff_restart.restart("w1:p2", "s1", "")

    assert fake.typed_lines("w1:p2")[-2:] == ["/clear", "/acg:pickup"]


def test_a_stale_claude_without_a_name_keeps_the_clear(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh Claude has no name, so a bare pickup could not find its threads."""
    _stale(monkeypatch, True)
    fake.add("w1:p2", kind="claude", real="s1", session="s1")

    handoff_restart.restart("w1:p2", "s1", "")

    assert fake.typed_lines("w1:p2")[-2:] == ["/clear", "/acg:pickup"]


@pytest.mark.parametrize(("work", "asked"), [
    (["shell · sleep 300"], []),
    # 狀態列沒列出來的:問了才知道,按 Esc 取消後照樣清空
    (["workflow · review"], ["/exit"]),
])
def test_a_stale_claude_with_background_work_is_cleared_at_once(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch, work: list, asked: list,
) -> None:
    """2026-12-23: waiting for CI in the background kept the handoff stuck, asking to exit every minute."""
    _stale(monkeypatch, True)
    told: list[str] = []
    monkeypatch.setattr(pane_driver, "notify", told.append)
    pane = fake.add("w1:p2", kind="claude", real="s1", session="s1", name="n", background=list(work))
    pid, started = pane.pid, fake.clock.now
    pane_driver.claim_schedule("w1:p2")

    assert handoff_restart.run_detached(["w1:p2", "s1", ""]) == 0

    assert fake.typed_lines("w1:p2") == [*asked, "/clear", "/acg:pickup"]
    assert pane.pid == pid and pane.background == work
    assert fake.clock.now - started < 60
    assert len(told) == 1 and "沒有換成新版" in told[0] and "acg agents restart w1:p2" in told[0]


def test_a_relaunch_that_does_not_come_up_resumes_the_old_conversation(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stale(monkeypatch, True)
    fake.fresh_starts = False
    pane = fake.add("w1:p2", kind="claude", real="s1", session="s1", name="n")

    with pytest.raises(handoff_restart.RestartError, match="已接回原本的對話"):
        handoff_restart.restart("w1:p2", "s1", "")

    assert pane.kind == "claude" and pane.real == "s1"
    assert "/acg:pickup" not in fake.typed_lines("w1:p2")


def test_a_relaunch_stuck_blocked_does_not_claim_the_old_conversation_is_back(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 1.0.180: a blocked new binary swallowed the resume and the report said it was back."""
    _stale(monkeypatch, True)
    fake.resume_status = "blocked"
    fake.add("w1:p2", kind="claude", real="s1", session="s1", name="n")

    with pytest.raises(handoff_restart.RestartError) as caught:
        handoff_restart.restart("w1:p2", "s1", "")

    assert "已接回" not in str(caught.value)
    assert "claude -r s1" in str(caught.value)


def test_a_relaunch_whose_new_binary_is_idle_but_wrong_is_exited_and_resumed(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh process that came up on the old conversation is exited before the resume."""
    _stale(monkeypatch, True)
    fake.fresh_session = "s1"
    pane = fake.add("w1:p2", kind="claude", real="s1", session="s1", name="n")

    with pytest.raises(handoff_restart.RestartError, match="已接回原本的對話"):
        handoff_restart.restart("w1:p2", "s1", "")

    assert pane.kind == "claude" and pane.real == "s1"
    assert fake.typed_lines("w1:p2")[-1].startswith("claude -r s1")


def test_an_old_binary_that_exits_late_is_resumed_not_left_a_bare_shell(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 1.0.180: /exit timed out, the old program left later, the pane stayed a shell."""
    import time

    _stale(monkeypatch, True)
    pane = fake.add("w1:p2", kind="claude", real="s1", session="s1", name="n")
    late: dict = {}

    def submit(p: pane_fake.Pane, line: str) -> bool:
        if line == "/exit" and "at" not in late:
            late["at"] = fake.clock.now + pane_driver.EXIT_TIMEOUT + 5
            return True
        return False

    def sleep(seconds: float) -> None:
        fake.clock.sleep(seconds)
        if late.get("at") and fake.clock.now >= late["at"] and pane.kind:
            late["at"] = 0
            pane_fake.default_submit(fake, pane, "/exit")

    fake.on_submit = submit
    monkeypatch.setattr(time, "sleep", sleep)

    with pytest.raises(handoff_restart.RestartError, match="已接回原本的對話"):
        handoff_restart.restart("w1:p2", "s1", "")

    assert pane.kind == "claude" and pane.real == "s1"
    assert "/acg:pickup" not in fake.typed_lines("w1:p2")


# ─── Codex usage limit: resume on another account and continue ──

LIMIT_SCREEN = "■ You've hit your usage limit. Upgrade to Pro or try again at 10:03 PM.\n"


def _spent(fake: pane_fake.FakeHerdr, old: Path, sqlite: Path) -> pane_fake.Pane:
    return fake.add(
        "w1:pA", kind="codex", real=TA, scrollback=LIMIT_SCREEN,
        env={"CODEX_HOME": str(old), "CODEX_SQLITE_HOME": str(sqlite)},
    )


def test_a_spent_codex_resumes_on_the_other_account_and_continues(
    fake: pane_fake.FakeHerdr, two_accounts: "tuple[Path, Path, Path]",
) -> None:
    """2026-12-14: .codex-set ran out mid-task; the work should carry on under .codex-csl."""
    from ai_config import codex_quota

    old, new, sqlite = two_accounts
    pane = _spent(fake, old, sqlite)

    message = codex_quota.auto_switch("w1:pA", TA)

    assert pane.kind == "codex" and pane.real == TA
    assert pane.env.get("CODEX_HOME") == str(new)
    assert fake.typed_lines("w1:pA")[-1] == codex_quota.CONTINUE_TEXT
    assert new.name in message


def test_a_second_limit_soon_after_a_switch_stops_instead_of_bouncing(
    fake: pane_fake.FakeHerdr, two_accounts: "tuple[Path, Path, Path]",
) -> None:
    from ai_config import codex_quota

    old, _new, sqlite = two_accounts
    _spent(fake, old, sqlite)
    codex_quota.auto_switch("w1:pA", TA)
    typed = len(fake.typed_lines("w1:pA"))

    with pytest.raises(pane_driver.PaneError, match="已經自動換過"):
        codex_quota.auto_switch("w1:pA", TA)

    assert len(fake.typed_lines("w1:pA")) == typed


def test_with_no_account_left_the_pane_keeps_its_conversation_and_it_is_reported(
    fake: pane_fake.FakeHerdr, two_accounts: "tuple[Path, Path, Path]", monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import codex_quota

    old, _new, sqlite = two_accounts
    monkeypatch.setattr(agent_helpers, "_best_home", lambda homes, limits: None)
    reported: list = []
    monkeypatch.setattr(handoff_restart, "report_failure", lambda command, text: reported.append(text))
    pane = _spent(fake, old, sqlite)

    assert codex_quota.run_detached(["w1:pA", TA]) == 1

    assert pane.kind == "codex" and pane.env.get("CODEX_HOME") == str(old)
    assert codex_quota.CONTINUE_TEXT not in fake.typed_lines("w1:pA")
    assert reported and "沒有自動換帳號" in reported[0]


@pytest.mark.parametrize(("status", "error", "scheduled"), [
    ("failed", "You've hit your usage limit. Upgrade to Pro", True),
    ("failed", "stream disconnected before completion", False),
    ("completed", None, False),
])
def test_the_quota_hook_schedules_only_on_a_usage_limit(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
    status: str, error: "str | None", scheduled: bool,
) -> None:
    from ai_config import codex_quota

    fake.add("w1:pA", kind="codex", real=TA)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:pA")
    monkeypatch.setattr(pane_agents, "resolve_codex_pane", lambda thread, **_kw: "w1:pA")
    started: list = []
    monkeypatch.setattr(pane_driver, "spawn_detached", lambda args, pane: started.append(args))
    payload = {"hook_event_name": "PostModelRequest", "status": status, "error": error, "thread_id": TA}

    for _ in range(2):  # Codex 重試同一個請求也會再觸發
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
        assert codex_quota.run_hook([]) == 0

    assert started == ([[codex_quota.COMMAND, "w1:pA", TA]] if scheduled else [])


def test_a_limit_resolved_to_the_wrong_pane_switches_nothing(
    fake: pane_fake.FakeHerdr, two_accounts: "tuple[Path, Path, Path]",
) -> None:
    """Review 1.0.181: the resolver can land on a helper in the same folder; it must be refused."""
    from ai_config import codex_quota

    old, _new, sqlite = two_accounts
    other = _spent(fake, old, sqlite)  # 這格的對話是 TA

    with pytest.raises(pane_driver.PaneError, match="不是撞到上限的"):
        codex_quota.auto_switch("w1:pA", TB)

    assert other.env.get("CODEX_HOME") == str(old) and other.real == TA
    assert codex_quota.CONTINUE_TEXT not in fake.typed_lines("w1:pA")


def test_a_switch_that_cannot_continue_says_it_switched(
    fake: pane_fake.FakeHerdr, two_accounts: "tuple[Path, Path, Path]", monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import codex_quota

    old, new, sqlite = two_accounts
    _spent(fake, old, sqlite)
    reported: list = []
    monkeypatch.setattr(handoff_restart, "report_failure", lambda command, text: reported.append(text))
    real_type = pane_driver.type_into_agent

    def refuse_continue(pane, kind, session, line, **kw):
        if line == codex_quota.CONTINUE_TEXT:
            raise pane_driver.PaneError("輸入框有草稿")
        return real_type(pane, kind, session, line, **kw)

    monkeypatch.setattr(pane_driver, "type_into_agent", refuse_continue)

    assert codex_quota.run_detached(["w1:pA", TA]) == 1

    assert fake.panes["w1:pA"].env.get("CODEX_HOME") == str(new)
    assert reported and new.name in reported[0] and "沒有自動換帳號" not in reported[0]


def test_a_limit_with_no_pane_found_is_reported_not_dropped(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from ai_config import codex_quota

    monkeypatch.setattr(pane_agents, "resolve_codex_pane", lambda thread, **_kw: "")
    reported: list = []
    monkeypatch.setattr(handoff_restart, "report_failure", lambda command, text: reported.append(text))
    payload = {"hook_event_name": "PostModelRequest", "status": "failed",
               "error": "You've hit your usage limit.", "thread_id": TA}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))

    assert codex_quota.run_hook([]) == 0
    assert reported and "找不到" in reported[0]
# ─── agy's quota panel swallowed /exit ──────────────────────────

def test_an_open_agy_panel_is_closed_before_typing(fake: pane_fake.FakeHerdr) -> None:
    """2026-12-14: with its quota panel open, the /exit acg typed went nowhere and the restart failed."""
    pane = fake.add("w1:p9", kind="agy", real="c1", session="c1", pager=True)

    pane_driver.exit_agent("w1:p9", pane_agents.AGY, "c1", pane.pid)

    assert pane.kind is None
    assert fake.keys.count(("w1:p9", "Escape")) == 1


def test_a_panel_that_opens_as_exit_is_typed_gets_a_second_try(fake: pane_fake.FakeHerdr) -> None:
    pane = fake.add("w1:p9", kind="agy", real="c1", session="c1")
    opened = {"n": 0}

    def panel_on_first_exit(target: pane_fake.Pane, line: str) -> bool:
        if line == "/exit" and not opened["n"]:
            opened["n"] = 1
            target.pager = True
            return True
        return False

    fake.on_submit = panel_on_first_exit

    pane_driver.exit_agent("w1:p9", pane_agents.AGY, "c1", pane.pid)

    assert pane.kind is None


def test_no_escape_is_sent_to_agy_without_a_panel(fake: pane_fake.FakeHerdr) -> None:
    """Two escapes in agy rewind the conversation: never press one blind."""
    pane = fake.add("w1:p9", kind="agy", real="c1", session="c1")

    pane_driver.exit_agent("w1:p9", pane_agents.AGY, "c1", pane.pid)

    assert pane.kind is None
    assert not [k for p, k in fake.keys if p == "w1:p9" and k.lower() in ("esc", "escape")]
