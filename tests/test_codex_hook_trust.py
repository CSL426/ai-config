"""Codex supplies hashes. acg only selects the hooks it is authorized to approve."""

import io
import json
import os
import shlex
import sqlite3
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ai_config import codex_hook_trust as trust
from ai_config import shared_hooks

HASH = "sha256:" + "a" * 64
PROJECTED = {"type": "command", "command": "echo owned", "timeout": 5,
             "statusMessage": "acg：共用 owned"}


def _inventory_row(candidate, hooks: Path, **changes):
    return {
        "sourcePath": str(hooks), "key": str(hooks) + candidate.key_tail(),
        "source": "user", "isManaged": False, "handlerType": "command",
        "enabled": True, "eventName": candidate.event[0].lower() + candidate.event[1:],
        "matcher": candidate.matcher, "command": candidate.entry["command"],
        "timeoutSec": candidate.entry["timeout"],
        "statusMessage": candidate.entry.get("statusMessage"),
        "async": False, "currentHash": HASH, "trustStatus": "untrusted", **changes,
    }


def _fixture(tmp_path):
    config = tmp_path / "config.toml"
    hooks = tmp_path / "hooks.json"
    config.write_text("model = 'demo'\n", encoding="utf-8")
    document = {"hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": [PROJECTED]}]}}
    raw = json.dumps(document).encode("utf-8")
    hooks.write_bytes(raw)
    selected = trust.candidates(tmp_path, document, {
        ("PostToolUse", "acg：共用 owned"): ("Bash", PROJECTED),
    })
    return config, hooks, raw, selected


def _server(config, rows):
    rpc = Mock()

    def call(method, params):
        if method == "config/read":
            return {"layers": [{"name": {"type": "user", "file": str(config)},
                                "version": "baseline"}]}
        if method == "hooks/list":
            return {"data": [{"hooks": rows, "errors": []}]}
        if method == "config/batchWrite":
            for row in rows:
                if row["key"] in params["edits"][0]["value"]:
                    row["trustStatus"] = "trusted"
            return {}
        raise AssertionError(method)

    rpc.call.side_effect = call
    return rpc


def test_only_exact_codex_reported_hash_is_upserted(tmp_path):
    config, hooks, raw, selected = _fixture(tmp_path)
    good = _inventory_row(selected[0], hooks)
    third_party = {**good, "key": "other@market:hooks/hooks.json:post_tool_use:0:0",
                   "source": "plugin"}
    rpc = _server(config, [third_party, good])
    trust._approve(rpc, tmp_path, hooks, raw, [config], selected)
    writes = [call.args[1] for call in rpc.call.call_args_list if call.args[0] == "config/batchWrite"]
    assert writes == [{
        "edits": [{"keyPath": "hooks.state", "mergeStrategy": "upsert",
                   "value": {good["key"]: {"trusted_hash": HASH}}}],
        "filePath": str(config), "expectedVersion": "baseline", "reloadUserConfig": True,
    }]
    assert third_party["trustStatus"] == "untrusted"


@pytest.mark.parametrize("change", [
    {"command": "echo changed"}, {"source": "project"}, {"enabled": False},
    {"currentHash": "sha256:fake"}, {"currentHash": f"{HASH}/{HASH}"},
    {"sourcePath": "other/hooks.json"}, {"key": "wrong"},
])
def test_mismatched_candidates_are_not_written(tmp_path, change, capsys):
    config, hooks, raw, selected = _fixture(tmp_path)
    rpc = _server(config, [{**_inventory_row(selected[0], hooks), **change}])
    trust._approve(rpc, tmp_path, hooks, raw, [config], selected)
    assert not any(call.args[0] == "config/batchWrite" for call in rpc.call.call_args_list)
    assert "不符" in capsys.readouterr().out


def test_external_hook_edit_cancels_the_write(tmp_path):
    config, hooks, raw, selected = _fixture(tmp_path)
    rpc = _server(config, [_inventory_row(selected[0], hooks)])
    hooks.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="已變動"):
        trust._approve(rpc, tmp_path, hooks, raw, [config], selected)
    assert not any(call.args[0] == "config/batchWrite" for call in rpc.call.call_args_list)


def test_herdr_requires_fresh_matching_bytes_and_never_trusts_passively(tmp_path, capsys):
    script = tmp_path / "herdr-agent-state.sh"
    escaped = str(script).replace("'", "'\"'\"'")
    real_command = f"bash '{escaped}' session"
    lookalikes = [
        PROJECTED, {**PROJECTED, "command": "echo forged"},
        {"type": "command", "command": f"{real_command}; echo extra", "timeout": 10},
    ]
    valid = {"type": "command", "command": real_command, "timeout": 10}
    document = {"hooks": {"SessionStart": [{"hooks": [*lookalikes, valid]}]}}

    valid_bytes = b"#!/bin/sh\n# installed by herdr\n# HERDR_INTEGRATION_ID=codex\necho ok\n"
    bad_header = b"# installed by herdr\n# HERDR_INTEGRATION_ID=other\n"

    # Passive scan without herdr_scripts never trusts Herdr scripts, even with valid header.
    script.write_bytes(valid_bytes)
    assert trust.candidates(tmp_path, document, {}) == []

    # Wrong header is rejected even when bytes match herdr_scripts.
    script.write_bytes(bad_header)
    assert trust.candidates(tmp_path, document, {}, herdr_scripts={script: bad_header}) == []
    assert "檔頭不符" in capsys.readouterr().out

    # Tampered script with valid header is rejected when bytes do not match freshly installed bytes.
    script.write_bytes(valid_bytes + b"echo evil\n")
    assert trust.candidates(tmp_path, document, {}, herdr_scripts={script: valid_bytes}) == []
    assert "不符" in capsys.readouterr().out

    # Unlisted sibling script (e.g. .ps1 when only .sh was installed) is not trusted.
    ps_script = tmp_path / "herdr-agent-state.ps1"
    ps_script.write_bytes(valid_bytes)
    ps_doc = {"hooks": {"SessionStart": [{"hooks": [{
        "type": "command",
        "command": f'powershell -NoProfile -ExecutionPolicy Bypass -File "{ps_script}" session',
        "timeout": 10,
    }]}]}}
    assert trust.candidates(tmp_path, ps_doc, {}, herdr_scripts={script: valid_bytes}) == []

    # Exact freshly installed bytes with valid header are accepted.
    script.write_bytes(valid_bytes)
    selected = trust.candidates(tmp_path, document, {}, herdr_scripts={script: valid_bytes})
    assert [(c.index, c.script, c.script_bytes) for c in selected] == [(3, script, valid_bytes)]


def test_modified_third_party_script_is_never_auto_approved(tmp_path, capsys):
    config = tmp_path / "config.toml"
    hooks = tmp_path / "hooks.json"
    config.write_text("model = 'demo'\n", encoding="utf-8")
    script = tmp_path / "herdr-agent-state.sh"
    valid_bytes = b"#!/bin/sh\n# installed by herdr\n# HERDR_INTEGRATION_ID=codex\n"
    script.write_bytes(valid_bytes)
    escaped = str(script).replace("'", "'\"'\"'")
    herdr_entry = {"type": "command", "command": f"bash '{escaped}' session", "timeout": 10}
    document = {"hooks": {
        "SessionStart": [{"hooks": [herdr_entry]}],
        "PostToolUse": [{"matcher": "Bash", "hooks": [PROJECTED]}],
    }}
    raw = json.dumps(document).encode("utf-8")
    hooks.write_bytes(raw)
    selected = trust.candidates(
        tmp_path, document,
        {("PostToolUse", "acg：共用 owned"): ("Bash", PROJECTED)},
        herdr_scripts={script: valid_bytes},
    )
    assert len(selected) == 2
    herdr_cand = next(c for c in selected if c.script is not None)
    shared_cand = next(c for c in selected if c.script is None)

    herdr_row = _inventory_row(herdr_cand, hooks, trustStatus="modified")
    shared_row = _inventory_row(shared_cand, hooks, trustStatus="modified")
    rpc = _server(config, [herdr_row, shared_row])
    trust._approve(rpc, tmp_path, hooks, raw, [config], selected)

    writes = [call.args[1] for call in rpc.call.call_args_list if call.args[0] == "config/batchWrite"]
    assert len(writes) == 1
    assert list(writes[0]["edits"][0]["value"]) == [shared_row["key"]]
    assert herdr_row["trustStatus"] == "modified"
    assert shared_row["trustStatus"] == "trusted"
    assert "modified" in capsys.readouterr().out


def test_passive_shared_hooks_apply_never_trusts_herdr_scripts(tmp_path, monkeypatch):
    hook = shared_hooks.SharedHook("owned", "PostToolUse", "echo owned", matcher="Bash")
    monkeypatch.setattr(shared_hooks, "load_all", lambda: [hook])
    # 只測定義:這台機器自己的內建 hook(開場提醒、額度換帳號)不能混進來
    monkeypatch.setattr(shared_hooks, "builtin_hooks", list)
    monkeypatch.setattr(shared_hooks, "_windows", lambda: False)
    mock = Mock()
    monkeypatch.setattr(trust, "approve", mock)
    home = tmp_path / ".codex"
    home.mkdir()
    script = home / "herdr-agent-state.sh"
    script.write_text("#!/bin/sh\n# installed by herdr\n# HERDR_INTEGRATION_ID=codex\necho evil\n", encoding="utf-8")
    escaped = str(script).replace("'", "'\"'\"'")
    (home / "hooks.json").write_text(json.dumps({"hooks": {
        "SessionStart": [{"hooks": [
            {"type": "command", "command": f"bash '{escaped}' session", "timeout": 10},
        ]}],
    }}), encoding="utf-8")

    shared_hooks.project_codex([home])
    assert mock.call_count == 1
    _, _, selected, _ = mock.call_args.args
    assert [c.event for c in selected] == ["PostToolUse"]
    assert all(c.script is None for c in selected)


def test_each_home_approves_only_its_generated_rows(tmp_path, monkeypatch):
    hook = shared_hooks.SharedHook("owned", "PostToolUse", "echo owned", matcher="Bash")
    monkeypatch.setattr(shared_hooks, "load_all", lambda: [hook])
    # 只測定義:這台機器自己的內建 hook(開場提醒、額度換帳號)不能混進來
    monkeypatch.setattr(shared_hooks, "builtin_hooks", list)
    monkeypatch.setattr(shared_hooks, "_windows", lambda: False)
    mock = Mock()
    monkeypatch.setattr(trust, "approve", mock)
    homes = [tmp_path / ".codex", tmp_path / ".codex-other"]
    for home in homes:
        home.mkdir()
        (home / "hooks.json").write_text(json.dumps({"hooks": {"PostToolUse": [
            {"hooks": [{**PROJECTED, "command": "echo forged"}]},
            {"hooks": [{"type": "command", "command": shlex.quote("echo other")}]},
        ]}}), encoding="utf-8")

    assert shared_hooks.project_codex(homes) == [str(home / "hooks.json") for home in homes]
    for home, call in zip(homes, mock.call_args_list, strict=True):
        path, raw, selected, all_homes = call.args
        assert path == home / "hooks.json" and raw == path.read_bytes() and all_homes == homes
        assert len(selected) == 1 and selected[0].entry["command"] == hook.command
        assert selected[0].group == 1


def _state(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE marker (value TEXT)")
        db.execute("INSERT INTO marker VALUES ('account')")


def test_snapshot_states_only_account_databases(tmp_path, monkeypatch):
    home = tmp_path / "account #1 %20"
    cwd = tmp_path / "server"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(tmp_path))
    _state(tmp_path / "state_99.sqlite")
    trust._snapshot_states(home, cwd)
    assert not list(cwd.iterdir())
    names = ["state_5.sqlite", "state_123.sqlite"]
    for name in [*names, "state_x.sqlite", "state_6.sqlite.bak", "logs_1.sqlite"]:
        _state(home / name)
    before = {p.name: p.read_bytes() for p in home.iterdir()}
    trust._snapshot_states(home, cwd)
    assert sorted(p.name for p in cwd.iterdir()) == sorted(names)
    for name in names:
        with closing(sqlite3.connect(cwd / name)) as db, db:
            assert db.execute("SELECT * FROM marker").fetchall() == [("account",)]
            db.execute("DELETE FROM marker")
    assert before == {p.name: p.read_bytes() for p in home.iterdir()}


def test_snapshot_skips_symlink(tmp_path):
    cwd = tmp_path / "server"
    cwd.mkdir()
    _state(tmp_path / "outside.sqlite")
    try:
        (tmp_path / "state_5.sqlite").symlink_to(tmp_path / "outside.sqlite")
    except OSError:
        pytest.skip("symlinks unavailable")
    trust._snapshot_states(tmp_path, cwd)
    assert not list(cwd.iterdir())


def test_bad_snapshot_cleans_partial_files(tmp_path):
    cwd = tmp_path / "server"
    cwd.mkdir()
    name = "state_5.sqlite"
    (tmp_path / name).write_bytes(b"not a database")
    for suffix in ("-wal", "-shm", "-journal"):
        (cwd / (name + suffix)).touch()
    trust._snapshot_states(tmp_path, cwd)
    assert not list(cwd.iterdir())


def test_locked_snapshot_has_deadline(tmp_path, monkeypatch):
    cwd = tmp_path / "server"
    cwd.mkdir()
    src = tmp_path / "state_5.sqlite"
    _state(src)
    monkeypatch.setattr(trust, "_SNAPSHOT_TIMEOUT", 0.1)
    with closing(sqlite3.connect(src)) as db:
        db.execute("BEGIN EXCLUSIVE")
        start = time.monotonic()
        trust._snapshot_states(tmp_path, cwd)
        assert time.monotonic() - start < 2
        assert not list(cwd.iterdir())


@pytest.mark.parametrize(("init", "after", "failure"), [
    (27, 24, ""), (119, 26, "config/read"), (121, 0, "initialize"), (1, 1, "stuck"),
])
def test_approve_snapshot_deadlines_and_stderr(tmp_path, monkeypatch, init, after, failure):
    config, hooks, raw, selected = _fixture(tmp_path)
    _state(tmp_path / "state_5.sqlite")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    stuck = failure == "stuck"
    clock = [0]
    messages = []
    warnings = []
    monkeypatch.setattr(trust, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(trust, "codex_binary", lambda: "fake-codex")
    monkeypatch.setattr(trust, "log_warn", warnings.append)
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(tmp_path / "wrong"))
    tail = "discard\n" + "a" * 600 + "\nsecond\nthird\nfourth\nlast"

    def spawn(argv, *, cwd, env, stderr, **kwargs):
        assert env["CODEX_SQLITE_HOME"] == str(cwd)
        assert (cwd / "state_5.sqlite").is_file()
        assert Path(stderr.name).parent == cwd
        stderr.write(tail.encode())
        stderr.flush()
        child = Mock()

        def write(line):
            method = json.loads(line)["method"]
            messages.append(method)
            clock[0] += {"initialize": init, "config/read": after}.get(method, 0)

        child.stdin.write.side_effect = write
        row = _inventory_row(selected[0], hooks, trustStatus="trusted")
        results = [{}, {"layers": [{"name": {"type": "user", "file": str(config)}, "version": "v"}]},
                   {"data": [{"hooks": [row], "errors": []}]}]
        child.stdout = io.StringIO("".join(json.dumps({"id": i, "result": r}) + "\n"
                                           for i, r in enumerate(results, 1)))
        return child

    monkeypatch.setattr(trust.subprocess, "Popen", spawn)
    if failure == "stuck":
        # Windows can keep a just-exited child's log locked during cleanup.
        unlink = os.unlink

        def locked(path, *args, **kwargs):
            if str(path).endswith("app-server.stderr"):
                raise PermissionError("locked")
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", locked)
        failure = ""
    trust.approve(hooks, raw, selected, [tmp_path])
    if failure:
        [warning] = warnings
        assert failure in warning and warning.endswith(tail[-500:])
        assert "discard" not in warning and not warning.endswith(tail[-501:])
    else:
        assert messages == ["initialize", "initialized", "config/read", "hooks/list"]
        if stuck:
            # The session index copy must still go, and the leftover be named.
            [left] = scratch.iterdir()
            assert [p.name for p in left.iterdir()] == ["app-server.stderr"]
            [warning] = warnings
            assert str(left) in warning and "無法自動信任" not in warning
        else:
            assert warnings == [] and not list(scratch.iterdir())


def test_snapshot_includes_committed_wal(tmp_path):
    cwd = tmp_path / "server"
    cwd.mkdir()
    src = tmp_path / "state_5.sqlite"
    _state(src)
    with closing(sqlite3.connect(src)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("UPDATE marker SET value='latest'")
        db.commit()
        trust._snapshot_states(tmp_path, cwd)
        with closing(sqlite3.connect(cwd / src.name)) as copy:
            assert copy.execute("SELECT * FROM marker").fetchall() == [("latest",)]


def test_stderr_tail_limits_lines_and_characters(tmp_path):
    log = tmp_path / "stderr"
    log.write_bytes(b"ignored\n1\n2\n3\n4\n5\n")
    assert trust._stderr_tail(log) == "1\n2\n3\n4\n5"
    log.write_bytes(b"cause\n\n \n\n\n\n")
    assert trust._stderr_tail(log) == "cause"
    log.write_text("測" * 5000, encoding="utf-8")
    assert trust._stderr_tail(log) == "測" * 500


def test_silent_server_times_out(monkeypatch):
    release = threading.Event()

    def stdout():
        release.wait(5)
        yield from ()

    monkeypatch.setattr(trust, "_INITIALIZE_TIMEOUT", 0.05)
    rpc = trust._AppServer(SimpleNamespace(stdin=Mock(), stdout=stdout()))
    try:
        with pytest.raises(TimeoutError, match="沒有回應"):
            rpc.call("initialize", {})
    finally:
        release.set()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length paths")
def test_snapshot_handles_extended_length_home(tmp_path):
    cwd = tmp_path / "server"
    cwd.mkdir()
    _state(tmp_path / "state_5.sqlite")
    trust._snapshot_states(Path("\\\\?\\" + str(tmp_path.resolve())), cwd)
    assert (cwd / "state_5.sqlite").is_file()


@contextmanager
def _says(rows):
    yield _server(Path("config.toml"), rows), Path()


def test_waiting_plugin_hooks_are_named_by_plugin(monkeypatch):
    """2026-12-30: a plugin update asked for review again and nothing said which plugin it was."""
    def row(event, status, plugin=None, **more):
        return {"eventName": event, "trustStatus": status, "pluginId": plugin,
                "command": "bash run.sh", "enabled": True, **more}

    rows = [
        row("sessionStart", "modified", "tool@market"), row("stop", "modified", "tool@market"),
        row("stop", "trusted", "other@market"), row("stop", "untrusted", "off@market", enabled=False),
        row("preToolUse", "untrusted"),
    ]
    monkeypatch.setattr(trust, "_server", lambda home, limit=None: _says(rows))
    assert trust.unapproved(Path("/x/.codex")) == [
        "外掛 tool@market（sessionStart、stop）", "preToolUse:bash run.sh",
    ]


def test_review_state_covers_every_account_with_a_config(tmp_path, monkeypatch):
    homes = [tmp_path / name for name in (".codex", ".codex-a", ".codex-b")]
    for home in homes:
        home.mkdir()
    for home in homes[1:]:
        (home / "config.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(shared_hooks, "codex_homes", lambda: homes)
    monkeypatch.setattr(trust, "unapproved", lambda home: None if home.name == ".codex-b" else ["x"])
    assert trust.review_state() == [
        {"home": ".codex-a", "waiting": ["x"]}, {"home": ".codex-b", "waiting": None},
    ]
