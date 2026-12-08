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


def test_herdr_requires_a_literal_command_with_the_installer_header(tmp_path, capsys):
    script = tmp_path / "herdr-agent-state.sh"
    escaped = str(script).replace("'", "'\"'\"'")
    real_command = f"bash '{escaped}' session"
    lookalikes = [
        PROJECTED, {**PROJECTED, "command": "echo forged"},
        {"type": "command", "command": f"{real_command}; echo extra", "timeout": 10},
    ]
    valid = {"type": "command", "command": real_command, "timeout": 10}
    document = {"hooks": {"SessionStart": [{"hooks": [*lookalikes, valid]}]}}
    script.write_text("# installed by herdr\n# HERDR_INTEGRATION_ID=other\n", encoding="utf-8")
    assert trust.candidates(tmp_path, document, {}) == []
    assert "檔頭不符" in capsys.readouterr().out
    script.write_text("# installed by herdr\n# HERDR_INTEGRATION_ID=codex\n", encoding="utf-8")
    selected = trust.candidates(tmp_path, document, {})
    assert [(c.index, c.script) for c in selected] == [(3, script)]


def test_each_home_approves_only_its_generated_rows(tmp_path, monkeypatch):
    hook = shared_hooks.SharedHook("owned", "PostToolUse", "echo owned", matcher="Bash")
    monkeypatch.setattr(shared_hooks, "load_all", lambda: [hook])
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
