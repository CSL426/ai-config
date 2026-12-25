"""One registry strips and restores every acg hook, whatever registers next."""

import json
import os
import re
from pathlib import Path

import pytest

from ai_config import handoff_reminder, hooks, memory_paths, versions
from ai_config.commands.hooks import run_hooks
from ai_config.tools.claude import filter_claude_settings, merge_claude_settings


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    claude = tmp_path / ".claude"
    claude.mkdir()
    monkeypatch.setattr(hooks, "CLAUDE_HOME", claude)
    monkeypatch.setattr(memory_paths, "CLAUDE_HOME", claude)
    return claude


def _settings(home: Path) -> dict:
    return json.loads((home / "settings.json").read_text(encoding="utf-8"))


def test_every_registered_hook_is_stripped_by_one_pass(home: Path) -> None:
    for hook in hooks.REGISTRY.values():
        hooks.configure(hook, True)
    live = (home / "settings.json").read_text(encoding="utf-8")
    assert len(hooks.REGISTRY) >= 3
    for hook in hooks.REGISTRY.values():
        assert hook.marker in live

    gathered = json.loads(filter_claude_settings(live))

    assert gathered.get("hooks", {}) == {}


def test_a_hook_registered_later_needs_no_change_to_the_sync(home: Path) -> None:
    """The point of the table: a fourth hook is an entry, not a fourth layer."""
    later = hooks.Hook(
        name="pretend-future", marker=f"{hooks.PREFIX}未來的檢查",
        events=("PostToolUse",), command="__pretend", summary="x",
    )
    hooks.REGISTRY[later.name] = later
    try:
        hooks.configure(later, True)
        live = (home / "settings.json").read_text(encoding="utf-8")
        assert later.marker in live

        assert json.loads(filter_claude_settings(live)).get("hooks", {}) == {}
    finally:
        hooks.REGISTRY.pop(later.name)


def test_apply_puts_this_machines_hooks_back(home: Path) -> None:
    hooks.configure(hooks.COMMIT_STYLE, True)
    live = (home / "settings.json").read_text(encoding="utf-8")
    incoming = json.dumps({"statusLine": {"type": "command", "command": "shared"}})

    merged = json.loads(merge_claude_settings(incoming, live))

    assert merged["statusLine"]["command"] == "shared"
    markers = {
        h["statusMessage"]
        for rows in merged["hooks"].values() for r in rows for h in r["hooks"]
    }
    assert hooks.COMMIT_STYLE.marker in markers


def test_another_tools_hook_is_never_touched(home: Path) -> None:
    (home / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "theirs"}]},
    ]}}), encoding="utf-8")

    hooks.configure(hooks.COMMIT_STYLE, True)
    hooks.configure(hooks.COMMIT_STYLE, False)

    assert _settings(home)["hooks"]["PreToolUse"] == [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "theirs"}]}
    ]


def test_the_command_lists_and_toggles(
    home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert run_hooks(["list"]) == 0
    assert "commit-style" in capsys.readouterr().out
    assert run_hooks(["enable", "commit-style"]) == 0
    assert hooks.installed(hooks.read_settings(), hooks.COMMIT_STYLE)
    assert run_hooks(["disable", "commit-style"]) == 0
    assert not hooks.installed(hooks.read_settings(), hooks.COMMIT_STYLE)


def test_an_unknown_name_is_refused(home: Path) -> None:
    assert run_hooks(["enable", "nope"]) == 1
    assert run_hooks(["bogus"]) == 1


def test_hooks_point_at_the_launcher_not_a_version_directory(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # versions/<x>/ 會被清掉;指向那裡的 hook 會讓每個 prompt 都 ENOENT
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / ("ai-config.exe" if os.name == "nt" else "ai-config")
    launcher.write_text("")
    monkeypatch.setenv("AI_CONFIG_BIN_DIR", str(bin_dir))

    hooks.configure(hooks.COMMIT_STYLE, True)

    entry = _settings(home)["hooks"]["PreToolUse"][0]["hooks"][0]
    assert entry["command"] == str(launcher)


def test_refresh_repoints_a_hook_left_at_a_pruned_version(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hooks.configure(hooks.COMMIT_STYLE, True)
    document = _settings(home)
    entry = document["hooks"]["PreToolUse"][0]["hooks"][0]
    entry["command"] = str(tmp_path / "versions" / "1.0.75" / "ai-config")
    (home / "settings.json").write_text(json.dumps(document), encoding="utf-8")

    assert hooks.refresh() == [hooks.COMMIT_STYLE.name]
    assert "1.0.75" not in (home / "settings.json").read_text(encoding="utf-8")
    assert hooks.refresh() == []


def test_refresh_never_installs_a_hook_that_was_off(home: Path) -> None:
    (home / "settings.json").write_text("{}", encoding="utf-8")

    assert hooks.refresh() == []
    assert _settings(home) == {}


def test_refresh_leaves_a_correct_memory_entry_alone(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Windows 上它本來就對,apply 卻說「已改指向」,而且改寫時把資料庫路徑拔掉了
    hooks.configure(hooks.MEMORY_ENTRY, True)
    before = (home / "settings.json").read_text(encoding="utf-8")

    assert hooks.refresh() == []
    assert (home / "settings.json").read_text(encoding="utf-8") == before


def test_the_memory_entry_carries_the_data_directory(home: Path) -> None:
    from ai_config import memory_paths

    hooks.configure(hooks.MEMORY_ENTRY, True)

    entry = _settings(home)["hooks"]["SessionStart"][0]["hooks"][0]
    # 入口只認這台的資料庫路徑;少了它 hook 什麼都不做
    assert entry["args"][-2:] == ["__memory-project-entry", str(memory_paths.SCRIPT_DIR)]


def test_refresh_puts_back_a_data_directory_that_was_dropped(home: Path) -> None:
    from ai_config import memory_paths

    hooks.configure(hooks.MEMORY_ENTRY, True)
    document = _settings(home)
    for event in ("SessionStart", "UserPromptSubmit"):
        document["hooks"][event][0]["hooks"][0]["args"] = ["__memory-project-entry"]
    (home / "settings.json").write_text(json.dumps(document), encoding="utf-8")

    assert hooks.refresh() == ["memory-entry"]
    entry = _settings(home)["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    assert entry["args"][-1] == str(memory_paths.SCRIPT_DIR)


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ({"args": ["__memory-project-entry"]}, "已補回 hook 的參數:memory-entry"),
        ({"command": "/gone/versions/1.0.80/ai-config"},
         "已把 hook 改指向目前的執行檔:memory-entry"),
        ({"command": "/gone/ai-config", "args": ["__memory-project-entry"]},
         "已更新 hook 的執行檔與參數:memory-entry"),
    ],
)
def test_the_repair_message_names_what_was_repaired(
    home: Path, capsys: pytest.CaptureFixture[str], damage: dict, message: str,
) -> None:
    # 1.0.92 拔掉的是參數,訊息卻說改了執行檔;Windows 那邊讀了還以為路徑壞過
    hooks.configure(hooks.MEMORY_ENTRY, True)
    document = _settings(home)
    for event in ("SessionStart", "UserPromptSubmit"):
        document["hooks"][event][0]["hooks"][0].update(damage)
    (home / "settings.json").write_text(json.dumps(document), encoding="utf-8")

    hooks.refresh_all()

    output = capsys.readouterr()
    assert message in output.out + output.err


def test_enabling_memory_installs_what_the_registry_describes(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import memory_hooks

    monkeypatch.setattr(memory_paths, "CLAUDE_HOME", home)
    (home / "settings.json").write_text("{}", encoding="utf-8")
    memory_hooks.install(enabling=True)

    assert hooks.refresh() == [], "兩邊的定義不一致,refresh 就會把對的改掉"


def test_hooks_enable_handoff_reminder_installs_the_statusline_wrapper_too(
    home: Path,
) -> None:
    from ai_config import handoff_reminder as remind

    assert run_hooks(["enable", "handoff-reminder"]) == 0
    state = remind.status()
    assert state["installed"] and state["threshold"] == remind.DEFAULT_THRESHOLD
    assert "__handoff-statusline" in json.dumps(_settings(home)["statusLine"])

    assert run_hooks(["disable", "handoff-reminder"]) == 0
    assert not remind.status()["enabled"]
    assert "__handoff-statusline" not in json.dumps(_settings(home).get("statusLine", {}))


@pytest.mark.skipif(os.name == "nt", reason="the launcher picks the gate on Windows")
def test_busy_hooks_run_the_gate_and_go_back_without_it(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_CONFIG_BIN_DIR", str(tmp_path / "bin"))
    monkeypatch.setenv("AI_CONFIG_SHARE_DIR", str(tmp_path / "share"))
    for version, names in (("1.0.98", ["ai-config"]), ("1.0.99", ["ai-config", versions.HOOK_GATE])):
        app = versions.version_dir(version) / versions.APP_DIR
        app.mkdir(parents=True)
        for name in names:
            (app / name).touch(mode=0o755)
    acg, gate = str(versions.stable_path()), str(versions.hook_link())

    def commands() -> dict:
        found = {}
        for rows in _settings(home)["hooks"].values():
            for row in rows:
                for entry in row["hooks"]:
                    found[entry["statusMessage"]] = entry["command"]
        return {hook.name: found[hook.marker] for hook in hooks.REGISTRY.values()}

    def status_line() -> str:
        return _settings(home)["statusLine"]["command"].split(" __handoff-statusline ")[0]

    versions.activate("1.0.98")
    handoff_reminder.configure(True)
    for hook in hooks.REGISTRY.values():
        hooks.configure(hook, True)
    assert set(commands().values()) == {acg}
    assert status_line() == acg

    # 升到有 acg-hook 的版本:只有常跑的那幾個改走它,參數不變
    versions.activate("1.0.99")
    assert hooks.refresh_detail() == {
        name: {"command"} for name in ("handoff-reminder", "commit-style", "command-guard")
    }
    assert commands() == {
        "memory-entry": acg, "handoff-reminder": gate, "commit-style": gate, "command-guard": gate,
    }
    assert hooks.refresh_detail() == {}
    handoff_reminder.refresh()
    assert status_line() == gate and handoff_reminder.status()["installed"]

    versions.activate("1.0.98")
    handoff_reminder.refresh()
    assert status_line() == acg
    hooks.refresh_detail()
    assert set(commands().values()) == {acg}


@pytest.mark.skipif(os.name == "nt", reason="the launcher picks the gate on Windows")
def test_a_gate_that_cannot_run_is_never_linked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An open session keeps the command it read at its start, and would fail on every call."""
    monkeypatch.setenv("AI_CONFIG_BIN_DIR", str(tmp_path / "bin"))
    monkeypatch.setenv("AI_CONFIG_SHARE_DIR", str(tmp_path / "share"))
    app = versions.version_dir("1.0.99") / versions.APP_DIR
    app.mkdir(parents=True)
    (app / "ai-config").touch(mode=0o755)
    (app / versions.HOOK_GATE).touch(mode=0o644)
    versions.activate("1.0.99")
    assert os.readlink(versions.hook_link()) == "ai-config"


def test_the_launcher_and_the_gate_know_the_same_hooks() -> None:
    gated = {hook.command for hook in hooks.REGISTRY.values() if hook.gated} | {handoff_reminder.STATUS_COMMAND}
    root = Path(__file__).resolve().parents[1]
    launcher = (root / "launcher/src/main.rs").read_text(encoding="utf-8")
    listed = re.search(r"const GATED_HOOKS: [^=]*=\s*\[(.*?)\];", launcher, re.DOTALL)
    assert listed and set(re.findall(r'"([^"]+)"', listed[1])) == gated
    gate = (root / "hook/src/main.rs").read_text(encoding="utf-8")
    assert all(f'"{command}"' in gate for command in gated)
