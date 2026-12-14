"""Codex supplies hashes. acg only selects the hooks it is authorized to approve."""

import json
import shlex
from pathlib import Path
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
