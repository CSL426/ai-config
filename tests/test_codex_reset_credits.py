"""Codex reset coupons: read from the app-server, recorded, and warned about."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ai_config import keepalive_credits, keepalive_limits, keepalive_settings, memory_hooks

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
HOME = ".codex-demo"
# conftest 換掉了真的 read_result;要測 JSON-RPC 往返就得在換之前留一份
REAL_READ = keepalive_credits.read_result


def _at(**delta) -> int:
    return int((NOW + timedelta(**delta)).timestamp())


def _credit(expires: int, status: str = "available") -> dict:
    return {"id": "c", "resetType": "codexRateLimits", "status": status, "expiresAt": expires}


def _record(expiries, used=10.0, recorded=None) -> dict:
    return {
        "weekly": {"used_percent": used, "resets_at": _at(days=3)},
        "reset_credits": expiries,
        "credits_recorded_at": recorded if recorded is not None else _at(hours=-1),
    }


@pytest.fixture
def state(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(keepalive_settings, "_state_dir", lambda: tmp_path)
    return tmp_path


def test_available_coupons_are_listed_by_expiry() -> None:
    result = {"rateLimitResetCredits": {"availableCount": 2, "credits": [
        _credit(500), _credit(100), _credit(300, "redeemed"), {"status": "available"},
    ]}}

    assert keepalive_limits.parse_reset_credits(result) == [100, 500]


@pytest.mark.parametrize(
    "result",
    [None, {}, {"rateLimitResetCredits": None}, {"rateLimitResetCredits": {"credits": 3}}],
)
def test_a_result_without_coupons_parses_to_none_found(result) -> None:
    assert keepalive_limits.parse_reset_credits(result) == []


def test_a_coupon_expiring_soon_is_warned_about() -> None:
    summary, alerts = keepalive_limits.reset_reminders(_record([_at(hours=20), _at(days=10)]), NOW)

    assert "2 張重置券" in summary
    assert len(alerts) == 1
    assert "即將到期" in alerts[0]


def test_coupons_far_from_expiry_and_a_light_quota_stay_quiet() -> None:
    summary, alerts = keepalive_limits.reset_reminders(_record([_at(days=10)], used=40.0), NOW)

    assert "1 張重置券" in summary
    assert alerts == []


def test_a_nearly_used_up_quota_with_a_coupon_is_warned_about() -> None:
    _, alerts = keepalive_limits.reset_reminders(
        _record([_at(days=10)], used=keepalive_limits.NEAR_FULL_USE), NOW,
    )

    assert len(alerts) == 1
    assert "每週額度已用 85%" in alerts[0]


def test_a_weekly_window_that_already_reset_is_not_a_full_quota() -> None:
    record = _record([_at(days=10)], used=99.0)
    record["weekly"]["resets_at"] = _at(hours=-2)

    assert keepalive_limits.reset_reminders(record, NOW)[1] == []


@pytest.mark.parametrize("record", [
    _record([]),
    _record([_at(hours=-5)], used=99.0),
    _record([_at(hours=5)], recorded=_at(days=-4)),
    {"weekly": {"used_percent": 99.0, "resets_at": _at(days=1)}},
    None,
])
def test_no_usable_coupon_is_silent(record) -> None:
    assert keepalive_limits.reset_reminders(record, NOW) == ("", [])


def test_account_notes_carry_the_coupons_and_warnings(state: Path) -> None:
    keepalive_limits.write_json(keepalive_limits.limits_path(), {HOME: _record([_at(hours=5)], used=90.0)})

    note = keepalive_limits.account_notes(NOW)[HOME]

    assert "1 張重置券" in note
    assert note.count("【注意】") == 2


def test_remembering_coupons_keeps_the_recorded_limits(state: Path) -> None:
    keepalive_limits.remember(HOME, {"weekly": {"used_percent": 30.0, "resets_at": _at(days=2)}}, NOW)
    keepalive_limits.remember_credits(HOME, [_at(days=1)], NOW)

    kept = keepalive_limits.read_json(keepalive_limits.limits_path())[HOME]
    assert kept["weekly"]["used_percent"] == 30.0
    assert kept["reset_credits"] == [_at(days=1)]


def test_session_start_repeats_only_the_warnings(state: Path, capsys) -> None:
    keepalive_limits.write_json(keepalive_limits.limits_path(), {
        ".codex-a": _record([_at(hours=5)]),
        ".codex-b": _record([_at(days=10)], used=10.0),
    })
    start = {"hook_event_name": "SessionStart"}

    memory_hooks._announce_reset_credits({"hook_event_name": "UserPromptSubmit"})
    assert capsys.readouterr().out == ""
    memory_hooks._announce_reset_credits(start, now=NOW)
    out = capsys.readouterr().out
    assert ".codex-a" in out and ".codex-b" not in out


def test_session_start_is_silent_without_coupons(state: Path, capsys) -> None:
    memory_hooks._announce_reset_credits({"hook_event_name": "SessionStart"})

    assert capsys.readouterr().out == ""


def test_recording_stores_the_app_servers_coupons(state: Path, monkeypatch) -> None:
    result = {"rateLimitResetCredits": {"credits": [_credit(1234)]}}
    monkeypatch.setattr(keepalive_credits, "read_result", lambda home: result)

    assert keepalive_credits.record(Path(HOME)) is None
    assert keepalive_limits.read_json(keepalive_limits.limits_path())[HOME]["reset_credits"] == [1234]


def test_an_unanswered_app_server_is_reported_not_recorded(state: Path, monkeypatch) -> None:
    monkeypatch.setattr(keepalive_credits, "read_result", lambda home: None)

    assert "not recorded" in (keepalive_credits.record(Path(HOME)) or "")
    assert not keepalive_limits.limits_path().exists()


def test_the_app_server_is_asked_to_read_and_never_to_redeem() -> None:
    import ast

    tree = ast.parse(Path(keepalive_credits.__file__).read_text(encoding="utf-8"))
    strings = {
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "/" in node.value
        and not node.value.startswith("\n") and "\n" not in node.value
    }

    assert "account/rateLimits/read" in strings
    assert not any("consume" in text for text in strings)


@pytest.mark.skipif(os.name == "nt", reason="the fake codex is a shebang script, which Windows cannot run directly")
def test_the_json_rpc_exchange_reads_the_result(tmp_path: Path, monkeypatch) -> None:
    script = tmp_path / "fake-codex"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if m.get('id') == 1:\n"
        "        print(json.dumps({'id': 1, 'result': {}}), flush=True)\n"
        "    if m.get('id') == 2:\n"
        "        print(json.dumps({'id': 2, 'result': {'rateLimitResetCredits': {'credits': []}}}), flush=True)\n"
        "        break\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setattr(keepalive_settings, "tool_binary", lambda *a, **k: str(script))

    assert REAL_READ(tmp_path, timeout=10) == {"rateLimitResetCredits": {"credits": []}}


def test_read_result_enforces_overall_deadline_even_with_periodic_noise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import sys
    import time

    if os.name == "nt":
        pytest.skip("uses POSIX executable script")
    script = tmp_path / "noisy-codex"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, time\n"
        "while True:\n"
        "    print(json.dumps({'method': 'keepalive/ping'}), flush=True)\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setattr(keepalive_settings, "tool_binary", lambda *a, **k: str(script))

    started = time.monotonic()
    assert REAL_READ(tmp_path, timeout=0.3) is None
    elapsed = time.monotonic() - started
    assert elapsed < 1.5


def test_read_result_kills_grandchild_process_tree_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import sys
    import time

    if os.name == "nt":
        pytest.skip("uses POSIX process group check")
    pidfile = tmp_path / "grandchild.pid"
    wrapper = tmp_path / "wrapper-codex"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"gc = subprocess.Popen([{sys.executable!r}, '-c', 'import time; time.sleep(60)'])\n"
        f"Path({str(pidfile)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
        "print(json.dumps({'id': 2, 'result': {'rateLimitResetCredits': {'credits': []}}}), flush=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setattr(keepalive_settings, "tool_binary", lambda *a, **k: str(wrapper))

    assert REAL_READ(tmp_path, timeout=5.0) == {"rateLimitResetCredits": {"credits": []}}
    grandchild_pid = int(pidfile.read_text(encoding="utf-8"))
    # Give kernel a brief moment to reap the killed process group member
    dead = False
    for _ in range(40):
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            dead = True
            break
        time.sleep(0.05)
    assert dead, f"grandchild pid {grandchild_pid} survived read_result cleanup"


def test_terminate_tree_uses_taskkill_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    class FakeChild:
        pid = 4242

        def __init__(self) -> None:
            self.killed = False
            self.waited = False

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            self.waited = True
            return 0

    child = FakeChild()
    monkeypatch.setattr(keepalive_credits.os, "name", "nt")
    monkeypatch.setattr(
        keepalive_credits.subprocess, "run",
        lambda argv, **kwargs: seen.append(list(argv)),
    )

    keepalive_credits._terminate_tree(child)  # type: ignore[arg-type]

    assert seen == [["taskkill", "/T", "/F", "/PID", "4242"]]
    assert child.killed and child.waited
