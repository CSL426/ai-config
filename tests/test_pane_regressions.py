"""Regressions found by the three-model review of the pane-typing flows.

Each test drives a public entry point (restart, switch-account, handoff
restart, acg msg, the Codex pane resolver) against `pane_fake`, a herdr
answered at the subprocess boundary, and asserts on what reached the pane.
"""

import contextlib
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
        return f"CODEX_HOME={new}" in line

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
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda thread: None)

    handoff_restart.run_detached(["w1:p2", "__codex_status__", "my-thread"])

    assert "/new" not in fake.typed_lines("w1:p2")


def test_handoff_schedule_refuses_a_codex_pane_without_its_thread_id(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p2", kind="codex", real=TA)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p2")
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda thread: None)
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
