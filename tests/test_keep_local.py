"""Soft apply keeps what only this machine has; hard apply stays an exact mirror."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ai_config import applied_state, cli_dispatch, config, keep_local, paths
from ai_config.commands import apply, status
from ai_config.tools import agy, claude, codex

SKILL = "---\nname: {0}\ndescription: d\n---\n{1}\n"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()


class Machine:
    def __init__(self, root: Path) -> None:
        self.data, self.claude = root / "data", root / "home/.claude"
        self.codex, self.agy = root / "home/.codex", root / "home/.gemini/antigravity-cli"
        self.agents, self.agy_skills = root / "home/.agents/skills", root / "home/.gemini/config/skills"

    def share(self, files: "dict[str, str | None]") -> None:
        for name, text in files.items():
            path = self.data / name
            if text is None:
                path.unlink()
                if not any(path.parent.iterdir()):
                    path.parent.rmdir()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        _git(self.data, "add", "-A")
        _git(self.data, "commit", "-qm", "x")

    def own(self, files: "dict[str, str]") -> None:
        for name, text in files.items():
            path = self.claude / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")

    def settings(self) -> dict:
        return json.loads((self.claude / "settings.json").read_text(encoding="utf-8"))

    def apply(self, tool: str = "claude", mode: "str | None" = "soft") -> None:
        assert apply.apply_tools([tool], mode=mode, accept="any")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    m = Machine(tmp_path)
    m.data.mkdir()
    _git(m.data, "init", "-q")
    _git(m.data, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    _git(m.data, "config", "core.autocrlf", "false")
    moved = {
        paths.SCRIPT_DIR: m.data, paths.CLAUDE_HOME: m.claude, paths.CODEX_HOME: m.codex, paths.AGY_HOME: m.agy,
        paths.CODEX_CANONICAL_SKILLS: m.agents, paths.CODEX_LEGACY_SKILLS: m.codex / "skills",
        paths.AGY_CANONICAL_SKILLS: m.agy_skills,
        paths.AGY_LEGACY_SKILLS: tmp_path / "home/.gemini/antigravity/skills",
    }
    # 各模組 import 的是值不是名字,每一份都要換,漏一份就會動到真的
    for name, module in list(sys.modules.items()):
        if name.startswith("ai_config"):
            for key, value in list(vars(module).items()):
                if isinstance(value, Path) and value in moved:
                    monkeypatch.setattr(module, key, moved[value])
    for module in (claude, codex, agy):
        if hasattr(module, "claude_source_dir"):
            monkeypatch.setattr(module, "claude_source_dir", lambda: m.data / "claude")
    for tool, home in (("claude", m.claude), ("codex", m.codex), ("agy", m.agy)):
        home.mkdir(parents=True)
        monkeypatch.setitem(paths.TOOL_HOMES, tool, home)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    # 這裡只看檔案怎麼部署:備份、確認清單、鎖與 hook 投影各有自己的測試
    monkeypatch.setattr(apply, "create_backup", lambda *_, **__: tmp_path)
    monkeypatch.setattr(apply, "assert_tool_destinations_safe", lambda *_, **__: None)
    monkeypatch.setattr(apply, "preflight_windows_links", lambda *_, **__: None)
    monkeypatch.setattr(apply, "record_left_out", lambda *_: None)
    monkeypatch.setattr(apply, "_project_shared_hooks", lambda *_: None)
    monkeypatch.setattr(apply.apply_consent, "agree", lambda *_, **__: True)
    monkeypatch.setattr(apply.apply_consent, "collect", lambda *_, **__: [])
    m.share({
        "claude/CLAUDE.md": "shared rules\n",
        "claude/skills/one/SKILL.md": SKILL.format("one", "v1"),
        "claude/agents/writer.md": SKILL.format("writer", "v1"),
        "claude/settings.json": json.dumps({
            "enabledPlugins": {"remember@official": True, "old@official": True},
            "extraKnownMarketplaces": {"official": {"source": {"source": "github", "repo": "a/b"}}},
            "theme": "dark",
        }),
        "codex/config.toml": '[tui]\nstatus_line = ["model"]\n',
        "agy/settings.json": '{"theme": "dark"}',
    })
    return m


# 有自己一套的電腦:獨有外掛、hook、一個技能與它的 5 個代理
OWN_HOOK = {"matcher": "Bash", "hooks": [{"type": "command", "command": "mine.sh"}]}
OWN = {
    "skills/house-style/SKILL.md": SKILL.format("house-style", "mine"),
    "skills/house-style/scripts/run.py": "print(1)\n",
    **{f"agents/house-style-{i}.md": SKILL.format(f"house-style-{i}", "mine") for i in range(5)},
    "settings.json": json.dumps({
        "model": "opus",
        "enabledPlugins": {"superpowers@official": True, "figma@mine": True, "off@mine": False,
                           "remember@official": False},
        "extraKnownMarketplaces": {"mine": {"source": {"source": "github", "repo": "c/d"}}},
        "hooks": {"PreToolUse": [OWN_HOOK]},
        "spinnerTipsEnabled": False,
    }),
}


def test_soft_keeps_a_laptop_with_its_own_plugins_hook_skill_and_agents(machine, capsys):
    machine.own(OWN)
    machine.apply()
    after = machine.settings()
    assert after["enabledPlugins"] == {
        "remember@official": True, "old@official": True,  # 兩邊都有的照共用版
        "superpowers@official": True, "figma@mine": True, "off@mine": False,
    }
    assert set(after["extraKnownMarketplaces"]) >= {"official", "mine"}
    assert OWN_HOOK in after["hooks"]["PreToolUse"]
    assert after["model"] == "opus" and after["spinnerTipsEnabled"] is False and after["theme"] == "dark"
    for name in OWN:
        if name != "settings.json":
            assert (machine.claude / name).read_text(encoding="utf-8") == OWN[name]
    assert (machine.claude / "skills/one/SKILL.md").is_file() and (machine.claude / "agents/writer.md").is_file()
    out = capsys.readouterr().out
    assert "house-style" in out and "superpowers@official" in out
    # 再套用一次結果不變,自己的 hook 也不會變成兩個
    machine.apply()
    assert machine.settings() == after


def test_hard_is_still_the_default_and_an_exact_mirror(machine):
    machine.own(OWN)
    machine.apply(mode=None)
    assert not (machine.claude / "skills/house-style").exists()
    assert not list((machine.claude / "agents").glob("house-style-*"))
    assert set(machine.settings()["enabledPlugins"]) == {"remember@official", "old@official"}
    assert "PreToolUse" not in machine.settings().get("hooks", {})


def test_the_machine_setting_decides_and_a_flag_overrides_it(machine, monkeypatch, capsys):
    machine.own(OWN)
    assert cli_dispatch._apply_mode(["soft"]) == 0 and keep_local.mode() == "soft"
    machine.apply(mode=None)
    assert (machine.claude / "skills/house-style").is_dir()
    machine.apply(mode="hard")
    assert not (machine.claude / "skills/house-style").exists()
    assert cli_dispatch._apply_mode(["hard"]) == 0 and "apply_mode" not in config.load_config()
    assert cli_dispatch._apply_mode(["gentle"]) == 1
    config.save_value(keep_local.SETTING, "gentle")
    with pytest.raises(config.ConfigError):
        keep_local.mode()


def test_what_the_repository_dropped_goes_even_in_soft(machine):
    machine.apply()
    machine.own(OWN | {"settings.json": json.dumps(machine.settings() | {"spinnerTipsEnabled": False})})
    machine.share({
        "claude/skills/one/SKILL.md": None, "claude/skills/two/SKILL.md": SKILL.format("two", "v1"),
        "claude/agents/writer.md": None, "claude/agents/reader.md": SKILL.format("reader", "v1"),
        "claude/settings.json": json.dumps({"enabledPlugins": {"remember@official": True}}),
    })
    machine.apply()
    assert not (machine.claude / "skills/one").exists() and not (machine.claude / "agents/writer.md").exists()
    after = machine.settings()
    assert after["enabledPlugins"] == {"remember@official": True}
    assert "theme" not in after and "official" not in after.get("extraKnownMarketplaces", {})
    assert after["spinnerTipsEnabled"] is False and (machine.claude / "skills/house-style").is_dir()


def test_a_dropped_skill_this_machine_changed_stays_whole(machine):
    machine.share({"claude/skills/one/notes.md": "n\n"})
    machine.apply()
    machine.own({"skills/one/SKILL.md": SKILL.format("one", "my edit")})
    machine.share({"claude/skills/one/SKILL.md": None, "claude/skills/one/notes.md": None,
                   "claude/skills/two/SKILL.md": SKILL.format("two", "v1")})
    for _ in range(2):
        machine.apply()
        assert sorted(p.name for p in (machine.claude / "skills/one").iterdir()) == ["SKILL.md", "notes.md"]


def test_shared_wins_where_both_have_it_and_says_so(machine, capsys):
    machine.own({"skills/one/SKILL.md": SKILL.format("one", "my edit"), "skills/one/extra.md": "mine\n",
                 "CLAUDE.md": "my own rules\n"})
    machine.apply()
    assert "v1" in (machine.claude / "skills/one/SKILL.md").read_text(encoding="utf-8")
    assert (machine.claude / "skills/one/extra.md").is_file()
    assert (machine.claude / "CLAUDE.md").read_text(encoding="utf-8") == "shared rules\n"
    line = next(line for line in capsys.readouterr().out.splitlines() if "會換成共用版" in line)
    assert "CLAUDE.md" in line and "skills/one/SKILL.md" in line and "extra.md" not in line
    # 只是還沒更新的檔不是使用者改的,不用列
    machine.share({"claude/CLAUDE.md": "newer rules\n"})
    machine.apply()
    assert "會換成共用版" not in capsys.readouterr().out


def test_a_checkout_with_windows_line_endings_is_not_a_local_edit(machine):
    machine.apply()
    skill = machine.claude / "skills/one/SKILL.md"
    skill.write_bytes(skill.read_bytes().replace(b"\n", b"\r\n"))
    machine.share({"claude/skills/one/SKILL.md": None, "claude/skills/two/SKILL.md": SKILL.format("two", "v1")})
    machine.apply()
    assert not skill.exists()


def test_a_lost_history_keeps_rather_than_deletes(machine, capsys):
    machine.apply()
    state = applied_state._load()
    state[applied_state._repo_key()]["claude"] = "1" * 40
    applied_state.state_path().write_text(json.dumps(state), encoding="utf-8")
    machine.share({"claude/skills/one/SKILL.md": None, "claude/skills/two/SKILL.md": SKILL.format("two", "v1")})
    machine.apply()
    assert (machine.claude / "skills/one/SKILL.md").is_file()
    assert "分不出" in capsys.readouterr().out


def test_codex_keeps_its_own_keys_tables_and_added_files(machine):
    (machine.codex / "config.toml").write_text(
        'model = "x"\nweb_search = "live"\n\n[tui]\nstatus_line = ["mine"]\nresume_cwd = "current"\n'
        'notifications = [\n  "a",\n  "b",\n]\n\n[plugins."own@official"]\nenabled = true\n\n[mcp_servers.mine]\n'
        'command = "x"\n', encoding="utf-8",
    )
    (machine.agents / "one").mkdir(parents=True)
    (machine.agents / "one/mine.md").write_text("m\n", encoding="utf-8")
    machine.apply("codex")
    import tomllib

    after = tomllib.loads((machine.codex / "config.toml").read_text(encoding="utf-8"))
    assert after["tui"] == {"status_line": ["model"], "resume_cwd": "current", "notifications": ["a", "b"]}
    assert after["web_search"] == "live" and after["mcp_servers"]["mine"] == {"command": "x"}
    assert after["plugins"]["own@official"] == {"enabled": True} and after["model"] == "x"
    assert (machine.agents / "one/mine.md").is_file() and (machine.agents / "one/SKILL.md").is_file()
    machine.apply("codex")
    assert tomllib.loads((machine.codex / "config.toml").read_text(encoding="utf-8")) == after


def test_codex_drops_a_key_the_repository_dropped():
    before = '[tui]\na = 1\nb = 2\n'
    text, kept = keep_local.fold_codex('[tui]\na = 1\n', '[tui]\na = 1\nb = 2\nc = 3\n', before)
    assert text == '[tui]\nc = 3\na = 1\n' and kept == ["[tui] c"]


def test_agy_keeps_its_own_settings(machine):
    (machine.agy / "settings.json").write_text('{"theme": "light", "mine": 1}', encoding="utf-8")
    machine.apply("agy")
    assert json.loads((machine.agy / "settings.json").read_text(encoding="utf-8")) == {"theme": "dark", "mine": 1}


def test_status_follows_the_machine_setting(machine, monkeypatch, capsys):
    machine.own(OWN)
    monkeypatch.setattr(status, "_report_shared_hook_projection", lambda _: False)
    status.status_tool("claude")
    assert "apply removes" in capsys.readouterr().out
    config.save_value(keep_local.SETTING, "soft")
    status.status_tool("claude")
    out = capsys.readouterr().out
    assert "apply removes" not in out and "這台保留的技能:house-style" in out


def test_flags_reach_apply(monkeypatch):
    seen = []
    monkeypatch.setattr(cli_dispatch, "apply_tools", lambda tools, **kw: seen.append((tools, kw["mode"])))
    for flags, expected in ((["--soft"], "soft"), (["--hard"], "hard"), ([], None)):
        cli_dispatch.main(["apply", "claude", *flags], lambda: None)
        assert seen.pop() == (["claude"], expected)
    assert cli_dispatch.main(["apply", "--soft", "--hard"], lambda: None) == 1 and not seen


def test_folding_leaves_the_live_files_alone(machine, tmp_path):
    machine.own(OWN)
    copy = tmp_path / "copy"
    shutil.copytree(machine.claude, copy)
    stage = tmp_path / "stage"
    claude.stage_projection(stage)
    keep_local.fold("claude", stage)
    for path in copy.rglob("*"):
        if path.is_file():
            assert (machine.claude / path.relative_to(copy)).read_bytes() == path.read_bytes()


def test_a_write_to_the_real_deployments_is_refused():
    """2026-12-29: this file's first version emptied the real ~/.agents/skills.

    Asks the check itself; trying it on the real folders would be the accident again.
    """
    import os

    import conftest

    check = conftest._refuse_real_deployments
    for root in conftest._NEVER_WRITTEN:
        for event, args in (
            ("shutil.rmtree", (root, None)), ("os.mkdir", (f"{root}/x", 0o777, -1)),
            ("os.rename", ("/tmp/x", f"{root}/x", -1, -1)), ("open", (f"{root}/x", "w", os.O_WRONLY)),
        ):
            with pytest.raises(RuntimeError, match="真的設定"):
                check(event, args)
        check("open", (f"{root}/x", "r", os.O_RDONLY))
        check("shutil.rmtree", (f"{root}-elsewhere", None))
