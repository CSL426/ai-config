"""Sidebar hooks never talk to a live herdr session in these tests."""

import io
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from ai_config import agent_sidebar as sidebar
from ai_config import pane_agents, pane_driver
from ai_config.agent_sidebar import Usage, parse_usage

CODEX = "  GPT-6.3-Astra medium · Context 64% left · ~/openVman · main · 5h 36% left · weekly 90% left"


def test_status_lines() -> None:
    assert parse_usage("codex", CODEX) == Usage(64, 64, 10)
    assert Usage(64, 64, 10).color() == "g"
    assert parse_usage("codex", "GPT-6.2-Sol high · Context\n93% left · /tmp/w…") == Usage(93, None, None)
    assert parse_usage("agy", "1% left\n░▓▓▓▓▓▓▓▓▓ 94% left") == Usage(94, None, None)
    assert parse_usage("codex", CODEX + "\nother" * 8) is None
    assert parse_usage("codex", "Context 90% left · weekly 0% left") == Usage(90, None, 100)


@pytest.mark.parametrize(("value", "color"), [(14, "r"), (15, "y"), (29, "y"), (30, "g")])
def test_context(value: int, color: str) -> None:
    assert Usage(value, None, None).color() == color


@pytest.mark.parametrize(("value", "color"), [(70, "g"), (71, "y"), (90, "y"), (91, "r")])
def test_worst_usage(value: int, color: str) -> None:
    assert Usage(50, value, 10).color() == Usage(50, 10, value).color() == color
    assert Usage(10, value, None).color() == "r"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> dict:
    state = {"screen": CODEX, "title": "work", "name": "Alice", "label": "Review", "calls": []}

    def run(argv, **kwargs):
        state["calls"].append((argv, kwargs))
        _, kind, action, *_ = argv
        if (kind, action) == ("agent", "get") and "agent_error" in state:
            if state["agent_error"] == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            error = json.dumps({"error": {"code": state["agent_error"]}})
            out, err = ("", error) if state.get("stderr") else (error, "")
            return subprocess.CompletedProcess(argv, 1, out, err)
        if state.get("fail") == (kind, action):
            return subprocess.CompletedProcess(argv, 1, "{}", "failed")
        if action == "read":
            output = state["screen"]
        elif action == "list" and kind == "agent":
            output = json.dumps({"result": {"agents": state.get("agents", [{
                "agent": "codex", "pane_id": "w3:p4", "agent_status": "working", "cwd": str(Path.cwd()),
            }])}})
        elif action == "list" and kind == "session":
            output = json.dumps({"sessions": [{"default": True, "socket_path": "fake.sock"}]})
        elif action == "get":
            output = json.dumps({"result": {kind: {
                "terminal_title_stripped": state["title"], "label": state["label"], "name": state["name"],
            }}})
        else:
            output = "{}"
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sidebar, "find_herdr", lambda: "fake-herdr")
    monkeypatch.setenv("HERDR_SOCKET_PATH", "fake.sock")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p2")
    monkeypatch.setenv("HERDR_MACHINE_LABEL", "Lab")
    return state


def invoke(monkeypatch, now=100, tool="agy", raw="{}"):
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    assert sidebar.run_hook([tool], now=now) == 0


def reports(fake):
    return [argv for argv, _ in fake["calls"] if argv[2] == "report-metadata"]


@pytest.mark.parametrize("title", ["human@example: ~/x", r"C:\Windows\System32\cmd.exe", ""])
def test_report_and_throttle(fake, monkeypatch, title):
    fake.update(title=title, screen="14% left")
    for now in (100, 114):
        invoke(monkeypatch, now)
    assert reports(fake) == [[
        "fake-herdr", "pane", "report-metadata", "w1:p2", "--source", "acg-sidebar",
        "--token", "t_r=Lab Alice · Review", "--token", "n_r=Alice · Review",
        "--clear-token", "t_g", "--clear-token", "n_g", "--clear-token", "t_y", "--clear-token", "n_y",
        "--clear-token", "ctx",
    ]]
    assert len(fake["calls"]) == 4
    invoke(monkeypatch, 116)
    assert len(reports(fake)) == 2
    for _, kwargs in fake["calls"]:
        assert kwargs["timeout"] == 5 and not kwargs.get("shell")
        assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.mark.parametrize("field", ["thread_id", "session_id"])
def test_codex_resolution_and_length(fake, monkeypatch, tmp_path, field):
    resolve = Mock(return_value="w2:p5")
    monkeypatch.setattr(pane_agents, "resolve_codex_pane", resolve)
    fake.update(title="標" * 90, name="名" * 90)
    invoke(monkeypatch, tool="codex", raw=json.dumps({"session_id": "old", field: "id", "cwd": str(tmp_path)}))
    resolve.assert_called_once_with("id", fallback_pane="w1:p2", cwd=tmp_path, require_unique=True)
    [report] = reports(fake)
    assert report[3] == "w2:p5"
    assert report[7] == "t_g=Lab " + "標" * 76
    assert report[9] == "n_g=" + "名" * 80


@pytest.mark.parametrize("why", ["missing", "pane", "empty", "json", "oversize", "error"])
def test_silent_failure(fake, monkeypatch, capsys, why):
    if why == "missing":
        monkeypatch.setattr(sidebar, "find_herdr", lambda: None)
    if why == "pane":
        monkeypatch.delenv("HERDR_PANE_ID")
    if why == "empty":
        fake["screen"] = "nothing"
    if why == "error":
        monkeypatch.setattr(pane_driver, "run", Mock(side_effect=OSError))
    invoke(monkeypatch, raw={"json": "{", "oversize": " " * sidebar.MAX_INPUT + "{}"}.get(why, "{}"))
    assert not reports(fake)
    assert capsys.readouterr() == ("", "")


def test_binary_order(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    local = tmp_path / ".local/bin/herdr"
    local.parent.mkdir(parents=True)
    local.touch(mode=0o700)
    monkeypatch.setattr(sidebar.shutil, "which", lambda _: "from-path")
    monkeypatch.setenv("HERDR_BIN_PATH", sys.executable)
    assert sidebar.find_herdr() == sys.executable
    monkeypatch.setenv("HERDR_BIN_PATH", str(tmp_path / "missing"))
    assert sidebar.find_herdr() == "from-path"
    monkeypatch.setattr(sidebar.shutil, "which", lambda _: None)
    assert sidebar.find_herdr() == str(local)
    local.unlink()
    assert sidebar.find_herdr() is None


def test_dispatch_includes_nested_lookups(fake, monkeypatch):
    from ai_config.cli_dispatch import main

    monkeypatch.delenv("HERDR_SOCKET_PATH")
    monkeypatch.delenv("HERDR_SESSION", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"thread_id": "id", "cwd": str(Path.cwd())})))
    fake.update(label="ALICE", screen="Context 90% left · weekly 20% left")
    assert main(["__agent-sidebar", "codex"], lambda: pytest.fail("unexpected usage")) == 0
    [report] = reports(fake)
    assert report[3] == "w3:p4"
    assert report[7:10] == ["t_y=Lab work", "--token", "n_y=Alice"]
    for argv, kwargs in fake["calls"]:
        assert argv[0] == "fake-herdr"
        assert kwargs["timeout"] == 5


def test_machine_label(monkeypatch):
    monkeypatch.delenv("HERDR_MACHINE_LABEL", raising=False)
    monkeypatch.setattr(sidebar.socket, "gethostname", lambda: "test-host")
    monkeypatch.setattr(sys, "platform", "linux")
    assert sidebar.machine_label() == "test-host"
    monkeypatch.setattr(sys, "platform", "win32")
    assert sidebar.machine_label() == "Local"
    monkeypatch.setenv("HERDR_MACHINE_LABEL", "Override")
    assert sidebar.machine_label() == "Override"


@pytest.mark.parametrize("thread", ["", "  "])
def test_missing_thread_never_uses_daemon_pane(fake, monkeypatch, thread):
    invoke(monkeypatch, tool="codex", raw=json.dumps({"thread_id": thread}))
    assert fake["calls"] == []


@pytest.mark.parametrize("other", ["working", "idle", None])
def test_start_does_not_guess_between_matching_panes(fake, monkeypatch, other):
    fake["agents"] = [
        {"agent": "codex", "pane_id": "w3:p1", "agent_status": "idle", "cwd": str(Path.cwd())},
    ]
    if other:
        fake["agents"].append(dict(fake["agents"][0], pane_id="w3:p2", agent_status=other))
    monkeypatch.setenv("HERDR_PANE_ID", "w3:p2")
    invoke(monkeypatch, tool="codex", raw=json.dumps({
        "hook_event_name": "SessionStart", "thread_id": "abc", "cwd": str(Path.cwd()),
    }))
    assert [r[3] for r in reports(fake)] == ([] if other else ["w3:p1"])


def test_throttle_precedes_agent_and_socket_queries(fake, monkeypatch):
    monkeypatch.delenv("HERDR_SOCKET_PATH")
    monkeypatch.delenv("HERDR_SESSION", raising=False)
    invoke(monkeypatch, tool="codex", raw='{"thread_id":"abc"}')
    assert len(reports(fake)) == 1
    fake["calls"].clear()
    invoke(monkeypatch, tool="codex", raw='{"thread_id":"abc"}', now=111)
    assert fake["calls"] == []


@pytest.mark.parametrize("fail", [("pane", "get"), ("agent", "get"), None, ("pane", "report-metadata")])
def test_failed_refresh_can_retry_immediately(fake, monkeypatch, fail):
    fake.update(fail=fail, screen=CODEX if fail else "   ")
    invoke(monkeypatch)
    if fail != ("pane", "report-metadata"):
        assert not reports(fake)
    fake.update(fail=None, screen=CODEX)
    fake["calls"].clear()
    invoke(monkeypatch, now=101)
    assert len(reports(fake)) == 1


def test_slow_commands_share_a_deadline(fake, monkeypatch):
    monkeypatch.setattr(pane_driver.time, "monotonic", lambda: len(fake["calls"]) * 4.0)
    invoke(monkeypatch)
    assert not reports(fake)
    assert all(i * 4 + kwargs["timeout"] < 10 for i, (_, kwargs) in enumerate(fake["calls"]))


@pytest.mark.parametrize(("tool", "text", "expected"), [
    ("agy", "░▓ 94.5% left", Usage(94, None, None)),
    ("codex", "Context 93\n% left · 5h 12.5% left", Usage(93, 88, None)),
    ("codex", CODEX + "\n  " * 10, Usage(64, 64, 10)),
    ("codex", "example 5h 1% left\nContext 98% left", Usage(98, None, None)),
    ("codex", "Context 98% left\nexample weekly 1% left", Usage(98, None, None)),
    ("codex", "example 5h 1% left", None),
    ("codex", "weekly 20% left", None),
    ("codex", "Context notes\nconversation\n" + CODEX, Usage(64, 64, 10)),
    ("codex", "Context 90% left ·\n5h 34% left · weekly 93% left", Usage(90, 66, 7)),
])
def test_status_boundaries(tool, text, expected):
    assert parse_usage(tool, text) == expected


@pytest.mark.parametrize("wrapped", [
    "~/project · feat/demo-\nbranch · 5h 34% left · weekly 2% left",
    "~/pro\nject · main · 5h 34% left · weekly 2% left",
    "~/project/very/\nlong/folder/\nname · feat/demo-\nbranch · 5h 34% left · weekly 2% left",
])
def test_wrapped_path_and_branch_keep_quota(wrapped):
    usage = parse_usage("codex", f"Context 90% left · {wrapped}")
    assert usage == Usage(90, 66, 98)
    assert usage.color() == "r"


@pytest.mark.parametrize("tool", ["codex", "agy"])
@pytest.mark.parametrize("stderr", [False, True])
def test_unregistered_agent_falls_back_to_tool(fake, monkeypatch, tool, stderr):
    fake.update(agent_error="agent_not_found", stderr=stderr, title="", label="Review")
    invoke(monkeypatch, tool=tool, raw='{"thread_id":"abc"}')
    [report] = reports(fake)
    assert report[7:10] == [f"t_g=Lab {tool} · Review", "--token", f"n_g={tool} · Review"]


@pytest.mark.parametrize("error", ["timeout", "server_unavailable", "pane_not_found"])
def test_other_agent_failures_do_not_overwrite_names(fake, monkeypatch, error):
    fake.update(agent_error=error)
    invoke(monkeypatch)
    assert not reports(fake)


def test_status_survives_every_wrap_after_context_label():
    line = "Context 90% left · ~/project · feat/demo-branch · 5h 34% left · weekly 2% left"
    for cut in range(len("Context"), len(line)):
        screen = line[:cut] + "\n" + line[cut:]
        assert parse_usage("codex", screen) == Usage(90, 66, 98), screen


def test_conversation_after_path_is_not_a_quota_field():
    assert parse_usage("codex", "Context 90% left · ~/src\nexample weekly 1% left") == Usage(90, None, None)


def test_space_separated_quota_fields_still_work():
    assert parse_usage("codex", "Context 90% left 5h 34% left weekly 2% left") == Usage(90, 66, 98)
