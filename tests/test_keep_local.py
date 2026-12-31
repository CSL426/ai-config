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
                # git 不留空資料夾
                for folder in path.parents:
                    if folder == self.data or any(folder.iterdir()):
                        break
                    folder.rmdir()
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


# 用名字認,不用值:conftest 已經先換掉一部分模組的,值對不起來就會漏
_PLACES = {
    "SCRIPT_DIR": lambda m: m.data, "CLAUDE_HOME": lambda m: m.claude,
    "CODEX_HOME": lambda m: m.codex, "AGY_HOME": lambda m: m.agy,
    "CODEX_CANONICAL_SKILLS": lambda m: m.agents, "CODEX_LEGACY_SKILLS": lambda m: m.codex / "skills",
    "AGY_CANONICAL_SKILLS": lambda m: m.agy_skills,
    "AGY_CONFIG_RULES": lambda m: m.agy_skills.parent / "rules",
    "AGY_LEGACY_SKILLS": lambda m: m.agy.parent / "antigravity/skills",
}


@pytest.fixture
def machine(tmp_path, monkeypatch):
    m = Machine(tmp_path)
    m.data.mkdir()
    _git(m.data, "init", "-q")
    _git(m.data, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    _git(m.data, "config", "core.autocrlf", "false")
    # 各模組 import 的是值不是名字,每一份都要換,漏一份就會動到真的
    for name, module in list(sys.modules.items()):
        if name.startswith("ai_config"):
            for key, value in list(vars(module).items()):
                if isinstance(value, Path) and key in _PLACES:
                    monkeypatch.setattr(module, key, _PLACES[key](m))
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


@pytest.mark.parametrize("tool,folder", [("codex", "agents"), ("agy", "agy_skills")])
@pytest.mark.parametrize("change,stays", [("nothing", False), ("edit", True), ("add", True), ("lost history", True)])
def test_a_dropped_skill_leaves_codex_and_agy_only_when_untouched(machine, tool, folder, change, stays):
    machine.apply(tool)
    skill = getattr(machine, folder) / "one"
    if change == "edit":
        (skill / "SKILL.md").write_text("mine\n", encoding="utf-8")
    elif change == "add":
        (skill / "mine.md").write_text("mine\n", encoding="utf-8")
    elif change == "lost history":
        state = applied_state._load()
        state[applied_state._repo_key()][f"projected:{tool}"] = "1" * 40
        applied_state.state_path().write_text(json.dumps(state), encoding="utf-8")
    machine.share({"claude/skills/one/SKILL.md": None, "claude/skills/two/SKILL.md": SKILL.format("two", "v1")})
    for _ in range(2):
        machine.apply(tool)
        assert (skill / "SKILL.md").is_file() is stays
    assert (getattr(machine, folder) / "two/SKILL.md").is_file()


def test_agy_keeps_its_own_plugin_files(machine):
    machine.share({"claude/plugins/shared/a.json": "{}", "claude/plugins/old/a.json": "{}"})
    machine.apply("agy")
    (machine.agy / "plugins/mine").mkdir(parents=True)
    (machine.agy / "plugins/mine/a.json").write_text("{}", encoding="utf-8")
    machine.share({"claude/plugins/old/a.json": None})
    machine.apply("agy")
    assert sorted(path.name for path in (machine.agy / "plugins").iterdir()) == ["mine", "shared"]


def test_a_codex_server_both_have_is_never_a_mix():
    shared = '[mcp_servers.x]\ncommand = "bin"\n\n[tui]\na = 1\n'
    live = (
        '[mcp_servers.x]\ncommand = "npx"\nargs = ["-y", "pkg"]\n\n[mcp_servers.x.env]\nK = "v"\n\n'
        '[mcp_servers."my.own"]\nurl = "u"\n\n[mcp_servers."my.own".headers]\nH = "h"\n\n[tui]\nb = 2\n'
    )
    import tomllib

    text, _ = keep_local.fold_codex(shared, live, "")
    assert tomllib.loads(text) == {
        "mcp_servers": {"x": {"command": "bin"}, "my.own": {"url": "u", "headers": {"H": "h"}}},
        "tui": {"a": 1, "b": 2},
    }


def test_codex_array_entries_stay_or_go_as_a_group():
    import tomllib

    def entry(name: str) -> str:
        return f'[[skills.config]]\npath = "{name}"\n\n'

    def hook(name: str) -> str:
        return f'[[hooks.Stop]]\nmatcher = "{name}"\n\n[[hooks.Stop.hooks]]\ncommand = "{name}"\n\n'

    before = entry("a") + entry("b") + hook("a")
    assert keep_local.fold_codex("x = 1\n", before, before) == ("x = 1\n", [])
    text, _ = keep_local.fold_codex("x = 1\n", before + hook("mine") + entry("mine"), before)
    assert tomllib.loads(text) == {
        "x": 1, "skills": {"config": [{"path": "mine"}]},
        "hooks": {"Stop": [{"matcher": "mine", "hooks": [{"command": "mine"}]}]},
    }


@pytest.mark.parametrize("tool,name,live,ours,without", [
    ("codex", "codex/config.toml", '[tui]\nstatus_line = ["model"]\nextra = 1\n', "config.toml",
     '[tui]\nstatus_line = ["model"]\n'),
    ("agy", "agy/settings.json", '{"theme": "dark", "extra": 1}', "settings.json", '{"theme": "dark"}'),
])
def test_a_setting_this_machine_pushed_goes_when_the_repository_drops_it(machine, tool, name, live, ours, without):
    machine.apply(tool)
    (getattr(machine, tool) / ours).write_text(live, encoding="utf-8")
    machine.share({name: live})
    applied_state.record([tool])  # push 記的是這個,不動 projected
    machine.share({name: without})
    machine.apply(tool)
    assert "extra" not in (getattr(machine, tool) / ours).read_text(encoding="utf-8")


def test_a_change_made_while_the_question_waits_stops_the_apply(machine, monkeypatch, capsys):
    machine.own(OWN)

    def answer(*_, **__):
        machine.own({"agents/late.md": SKILL.format("late", "mine")})
        return True

    monkeypatch.setattr(apply.apply_consent, "agree", answer)
    assert not apply.apply_tools(["claude"], mode="soft")
    assert (machine.claude / "agents/late.md").is_file() and not (machine.claude / "skills/one").exists()
    assert "再跑一次" in "".join(capsys.readouterr())


def test_a_codex_array_both_have_keeps_this_machines_entries():
    import tomllib

    def hook(name: str) -> str:
        return f'[[hooks.Stop]]\nmatcher = "{name}"\n\n[[hooks.Stop.hooks]]\ncommand = "{name}"\n\n'

    text, _ = keep_local.fold_codex(
        hook("shared") + "[tui]\na = 1\n", hook("shared") + hook("mine") + hook("dropped"), hook("dropped"),
    )
    assert [row["matcher"] for row in tomllib.loads(text)["hooks"]["Stop"]] == ["shared", "mine"]
    assert [row["hooks"] for row in tomllib.loads(text)["hooks"]["Stop"]] == [
        [{"command": "shared"}], [{"command": "mine"}],
    ]


@pytest.mark.parametrize("tool,folder", [("codex", "agents"), ("agy", "agy_skills")])
def test_an_edited_skill_stays_when_the_repository_has_no_skills_left(machine, tool, folder):
    machine.apply(tool)
    skill = getattr(machine, folder) / "one/SKILL.md"
    skill.write_text("mine\n", encoding="utf-8")
    machine.share({"claude/skills/one/SKILL.md": None, "claude/agents/writer.md": None})
    for _ in range(2):
        machine.apply(tool)
        assert skill.read_text(encoding="utf-8") == "mine\n"
        assert not (skill.parents[1] / "writer").exists()


@pytest.mark.parametrize("tool,folder", [("claude", "claude/skills"), ("codex", "agents"), ("agy", "agy_skills")])
def test_a_dropped_skill_with_a_sign_in_file_stays_and_the_file_is_not_copied(machine, monkeypatch, tool, folder):
    """The backup leaves these out too, so deleting one is final."""
    machine.apply(tool)
    name, _, inside = folder.partition("/")
    secret = getattr(machine, name) / inside / "one/auth.json"
    secret.write_text("{}", encoding="utf-8")
    machine.share({"claude/skills/one/SKILL.md": None, "claude/skills/two/SKILL.md": SKILL.format("two", "v1")})
    staged = []
    real = keep_local.fold_all

    def fold_all(stages, **kwargs):
        real(stages, **kwargs)
        staged.extend(path.name for stage in stages.values() for path in stage.rglob("*"))

    monkeypatch.setattr(keep_local, "fold_all", fold_all)
    for _ in range(2):
        machine.apply(tool)
        assert secret.is_file()
    assert staged and "auth.json" not in staged


def test_agy_keeps_links_inside_its_own_plugins(machine):
    machine.share({"claude/plugins/shared/a.json": "{}"})
    mine = machine.agy / "plugins/mine"
    (mine / "1.2.0").mkdir(parents=True)
    (mine / "1.2.0/a.json").write_text("{}", encoding="utf-8")
    try:
        (mine / "current").symlink_to("1.2.0", target_is_directory=True)
        (mine / "b.json").symlink_to("1.2.0/a.json")
    except OSError:
        pytest.skip("this machine cannot create symlinks")
    for _ in range(2):
        machine.apply("agy")
        assert (mine / "current").is_symlink() and (mine / "current/a.json").read_text(encoding="utf-8") == "{}"
        assert (mine / "b.json").is_symlink() and (mine / "b.json").read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize("tool,folder", [("claude", "claude/skills"), ("codex", "agents")])
def test_a_cloned_skill_with_read_only_files_does_not_stop_the_apply(machine, tool, folder):
    name, _, inside = folder.partition("/")
    skill = getattr(machine, name) / inside / ("mine" if tool == "claude" else "one")
    (skill / ".git/objects").mkdir(parents=True)
    packed = skill / ".git/objects/ab"
    packed.write_bytes(b"x")
    packed.chmod(0o444)
    (skill / "notes.md").write_text("n\n", encoding="utf-8")
    for _ in range(2):
        machine.apply(tool)
        assert packed.read_bytes() == b"x" and packed.stat().st_mode & 0o222 == 0
        assert (skill / "notes.md").is_file()
    packed.chmod(0o644)


def test_an_empty_or_marked_file_is_read_like_a_hard_apply_reads_it(machine, capsys):
    machine.share({"claude/mcp.json": '{"mcpServers": {"s": {"command": "c"}}}'})
    (machine.agy / "mcp_config.json").write_text("", encoding="utf-8")
    machine.apply("agy")
    assert "s" in json.loads((machine.agy / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]
    (machine.codex / "config.toml").write_text("own = 1\n", encoding="utf-8-sig")
    machine.apply("codex")
    assert "own = 1" in (machine.codex / "config.toml").read_text(encoding="utf-8")
    (machine.agy / "mcp_config.json").write_text("{", encoding="utf-8")
    capsys.readouterr()
    assert not apply.apply_tools(["agy"], mode="soft")
    assert "mcp_config.json" in "".join(capsys.readouterr())


def test_status_survives_a_broken_file_and_does_not_threaten_an_untouched_folder(machine, monkeypatch, capsys):
    monkeypatch.setattr(status, "_report_shared_hook_projection", lambda _: False)
    config.save_value(keep_local.SETTING, "soft")
    machine.own({"commands/mine.md": "m\n"})
    machine.apply()
    capsys.readouterr()
    status.status_tool("claude")
    assert "apply removes" not in capsys.readouterr().out
    assert (machine.claude / "commands/mine.md").is_file()
    (machine.agy / "mcp_config.json").write_text("{", encoding="utf-8")
    machine.share({"claude/mcp.json": "{}"})
    status.status_tool("agy")
    assert "mcp_config.json" in capsys.readouterr().out


@pytest.mark.parametrize("tool,folder", [("codex", "agents"), ("agy", "agy_skills")])
def test_codex_and_agy_say_which_local_edits_the_shared_version_replaces(machine, tool, folder, capsys):
    machine.share({"claude/skills/two/SKILL.md": SKILL.format("two", "v1")})
    machine.apply(tool)
    (getattr(machine, folder) / "one/SKILL.md").write_text("mine\n", encoding="utf-8")
    machine.share({"claude/skills/two/SKILL.md": SKILL.format("two", "v2")})
    capsys.readouterr()
    machine.apply(tool)
    line = next(line for line in capsys.readouterr().out.splitlines() if "會換成共用版" in line)
    assert "one/SKILL.md" in line and "two" not in line


def test_agy_keeps_files_in_the_folder_apply_really_writes(machine, monkeypatch):
    """~/.gemini/antigravity-cli/skills is normally a link; a real folder there is allowed too."""
    monkeypatch.setattr(agy, "ensure_agy_shared_links", lambda: None)
    monkeypatch.setattr(agy, "WINDOWS_MODE", False)
    monkeypatch.setattr(paths, "WINDOWS_MODE", False)
    skills = machine.agy / "skills"
    skills.mkdir()
    machine.apply("agy")
    assert (skills / "one/SKILL.md").is_file()
    (skills / "one/mine.md").write_text("m\n", encoding="utf-8")
    (skills / "writer/SKILL.md").write_text("mine\n", encoding="utf-8")
    machine.share({"claude/agents/writer.md": None})
    for _ in range(2):
        machine.apply("agy")
        assert (skills / "one/mine.md").is_file()
        assert (skills / "writer/SKILL.md").read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize("tool", ["codex", "agy"])
def test_skills_still_in_the_old_folder_are_seen_before_they_move(machine, tool):
    legacy = {"codex": machine.codex / "skills", "agy": machine.agy.parent / "antigravity/skills"}[tool]
    for name in ("one", "old"):
        (legacy / name).mkdir(parents=True)
        (legacy / name / "SKILL.md").write_text("mine\n", encoding="utf-8")
    (legacy / "one/mine.md").write_text("m\n", encoding="utf-8")
    (legacy / ".ai-config-managed").write_text("old\none\n", encoding="utf-8")
    for _ in range(2):
        machine.apply(tool)
        now = {"codex": machine.agents, "agy": machine.agy_skills}[tool]
        assert (now / "old/SKILL.md").read_text(encoding="utf-8") == "mine\n"
        assert (now / "one/mine.md").is_file() and "v1" in (now / "one/SKILL.md").read_text(encoding="utf-8")


def test_project_always_mirrors_claude(monkeypatch):
    """Its source is ~/.claude, so the commit soft compares with says nothing about it."""
    import inspect

    from ai_config.commands import maintenance

    assert 'mode="hard"' in inspect.getsource(maintenance.do_project)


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
    monkeypatch.setattr(status, "claude_source_dir", lambda: machine.data / "claude")
    status.check_vendor_skill_candidates("claude")
    out = capsys.readouterr().out
    assert "會被 apply 刪掉" not in out and "push" in out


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


def test_no_module_still_points_at_the_real_places(machine):
    real = str(Path(paths.HOME))
    left = [
        f"{name}.{key}" for name, module in sys.modules.items() if name.startswith("ai_config")
        for key, value in vars(module).items() if key in _PLACES and isinstance(value, Path)
        and str(value).startswith(real) and not str(value).startswith(str(machine.data.parent))
    ]
    assert not left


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
