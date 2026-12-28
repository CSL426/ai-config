"""What the home page and push know about where this machine stands."""

import json
import subprocess
import time
from pathlib import Path

import pytest

from ai_config import applied_state, paths
from ai_config.gui_api import GuiApi


def _repo(root: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    # 開發機的全域 hook 會在每次 commit 掃憑證,測試不需要,也慢好幾倍
    subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", str(root / "no-hooks")], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    for tool in ("claude", "codex", "agy"):
        (root / tool).mkdir()
    return root


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = _repo(tmp_path / "data")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(applied_state, "SCRIPT_DIR", root)
    monkeypatch.setattr(paths, "SCRIPT_DIR", root)
    monkeypatch.setattr(paths, "CONFIG_ERROR", "")
    return root


def test_an_empty_repository_is_not_mistaken_for_saved_configuration(repo: Path) -> None:
    (repo / "claude/.gitkeep").write_text("", encoding="utf-8")
    assert not applied_state.repo_has_config(repo)
    (repo / "codex/config.toml").write_text('model = "x"\n', encoding="utf-8")
    assert applied_state.repo_has_config(repo)


def test_a_record_is_kept_per_repository(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not applied_state.has_record()
    applied_state.record(["claude", "memory"])  # memory 不是工具,不記
    assert applied_state.has_record()
    assert applied_state._recorded_commit("claude")
    # 換到另一個資料庫,舊庫的紀錄不算數
    other = _repo(repo.parent / "other")
    monkeypatch.setattr(applied_state, "SCRIPT_DIR", other)
    assert not applied_state.has_record()


def test_the_home_page_learns_what_a_new_machine_still_has_to_do(repo: Path) -> None:
    info = GuiApi().onboarding_info()
    assert info["configured"] is True
    assert info["repo_empty"] is True
    assert info["applied"] is False

    (repo / "claude/CLAUDE.md").write_text("rules\n", encoding="utf-8")
    applied_state.record(["claude"])
    info = GuiApi().onboarding_info()
    assert info["repo_empty"] is False
    assert info["applied"] is True


def test_pending_notice_only_counts_unmatched_commits(repo, monkeypatch, capsys):
    from ai_config import memory_hooks

    home = repo.parent / "live"
    home.mkdir()
    monkeypatch.setitem(paths.TOOL_HOMES, "claude", home)
    monkeypatch.setitem(paths.TOOL_HOMES, "codex", home / "unused")
    applied_state.record(["claude", "codex"])

    def change(name, text):
        path = repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        applied_state._git("add", name)
        assert applied_state._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "update")

    def notice():
        for fn in memory_hooks.SESSION_NOTICES:
            if fn.__name__ == "_announce_pending_config":
                fn({"hook_event_name": "SessionStart"})
        return capsys.readouterr().out

    change("memory/note", "ignore")
    change("codex/config.toml", "unused")
    change("claude/same", "already")
    (home / "same").write_text("already", encoding="utf-8")
    assert not notice()
    change("claude/CLAUDE.md", "rules")
    assert "共用設定有 1 次更新" in notice()
    change("claude/CLAUDE.md", "more")
    assert "共用設定有 2 次更新" in notice()
    applied_state.record(["claude"])
    assert not notice()


def _commit(repo: Path, name: str, text: "str | None") -> None:
    path = repo / name
    if text is None:
        path.unlink()
        # git pull 會把空掉的資料夾一起拿掉
        for folder in path.parents:
            if folder.parent == repo or any(folder.iterdir()):
                break
            folder.rmdir()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    applied_state._git("add", "-A", name)
    assert applied_state._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "update")


@pytest.fixture
def projected(repo, monkeypatch):
    """Live homes for Codex and agy, and an apply that writes what stage_projection says."""
    import shutil

    from ai_config import mirrors, skills
    from ai_config.tools import agy, codex

    live = {tool: repo.parent / "live" / tool for tool in ("codex", "agy")}
    for tool, home in live.items():
        home.mkdir(parents=True)
        monkeypatch.setitem(paths.TOOL_HOMES, tool, home)
    monkeypatch.setattr(paths, "CODEX_CANONICAL_SKILLS", live["codex"] / "skills")
    monkeypatch.setattr(paths, "CODEX_LEGACY_SKILLS", live["codex"] / "legacy")
    monkeypatch.setattr(paths, "AGY_HOME", live["agy"])
    monkeypatch.setattr(paths, "AGY_CANONICAL_SKILLS", live["agy"] / "skills")
    monkeypatch.setattr(paths, "AGY_LEGACY_SKILLS", live["agy"] / "legacy")
    for module in (skills, mirrors, codex, agy):
        monkeypatch.setattr(module, "SCRIPT_DIR", repo, raising=False)
    for module in (codex, agy):
        monkeypatch.setattr(module, "claude_source_dir", lambda: repo / "claude")

    def apply(tool: str) -> None:
        shutil.rmtree(live[tool])
        {"codex": codex, "agy": agy}[tool].stage_projection(live[tool])

    return apply


@pytest.mark.parametrize("name,tools", [
    ("claude/CLAUDE.md", {"codex"}),
    ("claude/rules/common/style.md", {"codex"}),
    ("claude/mcp.json", {"agy"}),
    ("claude/skills/one/SKILL.md", {"codex", "agy"}),
    ("claude/skills/one/scripts/run.py", {"codex", "agy"}),
    ("claude/agents/helper.md", {"codex", "agy"}),
    ("claude/shared/both/two/SKILL.md", {"codex", "agy"}),
    ("claude/shared/codex/three/SKILL.md", {"codex"}),
    ("claude/shared/agy/three/SKILL.md", {"agy"}),
    ("claude/commands/only-claude.md", set()),
    ("claude/settings.json", set()),
])
def test_pending_counts_what_is_projected_from_claude(repo, projected, name, tools):
    """2026-12-27: Codex and agy were a dozen skills behind and the notice counted one update."""
    from ai_config import pending_config

    text = "{}\n" if name.endswith(".json") else "---\nname: x\ndescription: d\nmodel: opus\n---\nbody\n"
    for tool in ("codex", "agy"):
        applied_state.state_path().unlink(missing_ok=True)
        applied_state.record([tool], applied=True)
        base = applied_state.recorded_commits()[tool]
        _commit(repo, name, text)
        assert len(pending_config.pending()) == (tool in tools), tool
        # 照 stage_projection 部署之後,就算紀錄還停在舊的 commit 也不該再提醒
        projected(tool)
        assert applied_state.recorded_commits()[tool] == base
        assert not pending_config.pending(), tool
        _commit(repo, name, None)
        applied_state.record([tool], applied=True)


def test_pending_skips_a_skill_that_a_shared_copy_replaces(repo, projected):
    from ai_config import pending_config

    _commit(repo, "claude/shared/codex/one/SKILL.md", "---\nname: one\ndescription: d\n---\ncodex\n")
    projected("codex")
    projected("agy")
    applied_state.record(["codex", "agy"], applied=True)
    _commit(repo, "claude/skills/one/SKILL.md", "---\nname: one\ndescription: d\n---\nclaude\n")
    projected("agy")
    assert not pending_config.pending()


def test_pending_counts_a_removed_skill(repo, projected):
    from ai_config import pending_config

    _commit(repo, "claude/skills/one/SKILL.md", "---\nname: one\ndescription: d\n---\nbody\n")
    projected("codex")
    applied_state.record(["codex"], applied=True)
    assert not pending_config.pending()
    _commit(repo, "claude/skills/one/SKILL.md", None)
    assert len(pending_config.pending()) == 1


@pytest.mark.parametrize("recorded_by", ["this version", "an older one"])
def test_pushing_everything_does_not_hide_what_codex_is_missing(repo, projected, recorded_by):
    """A push gathers; it does not write the skills Codex and agy get from claude/."""
    from ai_config import pending_config
    from ai_config.commands import push

    applied_state.record(["claude", "codex", "agy"], applied=recorded_by == "this version")
    _commit(repo, "claude/skills/one/SKILL.md", "---\nname: one\ndescription: d\n---\nbody\n")
    for _ in range(2):
        assert push._recorded(["claude", "codex", "agy"], 0) == 0
        assert applied_state.recorded_commits()["codex"] == (applied_state._git("rev-parse", "HEAD") or "").strip()
        assert len(pending_config.pending()) == 1
    projected("codex")
    assert len(pending_config.pending()) == 1
    projected("agy")
    assert not pending_config.pending()
    for tool in ("codex", "agy"):
        applied_state.record([tool], applied=True)
    _commit(repo, "claude/skills/one/SKILL.md", "---\nname: one\ndescription: d\n---\nnew\n")
    assert len(pending_config.pending()) == 1


@pytest.mark.parametrize("gone,kept", [
    ("claude/shared/both/one/SKILL.md", "claude/skills/one/SKILL.md"),
    ("claude/shared/both/one/run.py", "claude/skills/one/run.py"),
    ("codex/AGENTS.md", "claude/CLAUDE.md"),
    ("codex/rules/style.md", "claude/rules/style.md"),
])
def test_pending_is_quiet_when_another_source_supplies_the_same_file(repo, projected, gone, kept):
    from ai_config import pending_config

    text = "---\nname: one\ndescription: d\n---\nbody\n"
    for path in (gone, kept):
        _commit(repo, path, text)
    projected("codex")
    applied_state.record(["codex"], applied=True)
    _commit(repo, gone, None)
    assert not pending_config.pending()
    # 接手的那份內容不同,就真的有東西要套用
    _commit(repo, kept, text + "more\n")
    assert pending_config.pending()


@pytest.mark.parametrize("name,tool", [
    ("codex/skills/one/SKILL.md", "codex"), ("codex/rules/style.md", "codex"), ("codex/AGENTS.md", "codex"),
    ("agy/skills/one/SKILL.md", "agy"), ("agy/mcp_config.json", "agy"),
])
def test_a_push_does_not_hide_files_it_never_gathers(repo, projected, name, tool):
    """From a tool's own folder a push only gathers config.toml or settings.json."""
    from ai_config import pending_config
    from ai_config.commands import push

    applied_state.record(["codex", "agy"], applied=True)
    _commit(repo, name, "---\nname: one\ndescription: d\n---\nbody\n")
    push._recorded(["codex", "agy"], 0)
    assert len(pending_config.pending()) == 1
    projected(tool)
    assert not pending_config.pending()


def test_a_push_settles_the_file_it_did_gather(repo, projected):
    from ai_config import pending_config
    from ai_config.commands import push

    applied_state.record(["codex"], applied=True)
    # 本機的 config.toml 多了機器自己的設定,永遠不會跟資料庫一字不差
    _commit(repo, "codex/config.toml", 'model = "a"\n')
    push._recorded(["codex"], 0)
    assert not pending_config.pending()


def test_a_rebased_commit_does_not_silence_the_reminder(repo, projected):
    from ai_config import pending_config

    applied_state.record(["codex"], applied=True)
    start = (applied_state._git("rev-parse", "HEAD") or "").strip()
    _commit(repo, "claude/skills/mine/SKILL.md", "---\nname: mine\ndescription: d\n---\nbody\n")
    projected("codex")
    applied_state.record(["codex"], applied=True)
    # 每晚的 rebase 改寫了那個 commit;內容還在,編號不在 HEAD 的歷史裡了
    assert applied_state._git("reset", "--hard", start) is not None
    _commit(repo, "claude/skills/theirs/SKILL.md", "---\nname: theirs\ndescription: d\n---\nbody\n")
    _commit(repo, "claude/skills/mine/SKILL.md", "---\nname: mine\ndescription: d\n---\nbody\n")
    assert len(pending_config.pending()) == 1


def test_one_unusable_record_does_not_silence_the_other_tools(repo, projected):
    from ai_config import pending_config

    applied_state.record(["codex", "agy"], applied=True)
    _commit(repo, "claude/mcp.json", "{}\n")
    state = applied_state._load()
    state[applied_state._repo_key()].update({"codex": "1" * 40, "projected:codex": "1" * 40})
    applied_state.state_path().write_text(json.dumps(state), encoding="utf-8")
    assert len(pending_config.pending()) == 1


def test_a_broken_skill_file_counts_instead_of_silencing_everything(repo, projected):
    from ai_config import pending_config

    applied_state.record(["codex"], applied=True)
    _commit(repo, "claude/skills/one/SKILL.md", "---\nname: one\nno closing line\n")
    (repo.parent / "live/codex/skills/one").mkdir(parents=True)
    (repo.parent / "live/codex/skills/one/SKILL.md").write_text("old", encoding="utf-8")
    _commit(repo, "claude/CLAUDE.md", "rules\n")
    assert len(pending_config.pending()) == 2


def test_agy_is_not_missing_the_rules_only_codex_gets(repo, projected):
    """The tools usually share one recorded commit, so their scopes are read together."""
    from ai_config import pending_config

    applied_state.record(["codex", "agy"], applied=True)
    _commit(repo, "claude/rules/style.md", "rules\n")
    assert len(pending_config.pending()) == 1
    projected("codex")
    assert not pending_config.pending()


def test_a_slow_git_still_gets_the_reminder_out(repo, monkeypatch):
    """Starting git once takes about 0.1 s on Windows; a tight limit silenced the reminder there."""
    from ai_config import pending_config

    home = repo.parent / "live"
    home.mkdir()
    monkeypatch.setitem(paths.TOOL_HOMES, "claude", home)
    applied_state.record(["claude"])
    (repo / "claude" / "CLAUDE.md").write_text("rules", encoding="utf-8")
    applied_state._git("add", "claude/CLAUDE.md")
    assert applied_state._git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "update")
    real = pending_config._git

    def slow(deadline, *args):
        time.sleep(0.12)
        return real(deadline, *args)

    monkeypatch.setattr(pending_config, "_git", slow)
    assert len(pending_config.pending()) == 1
    monkeypatch.setattr(pending_config, "_BUDGET", 0.18)
    with pytest.raises((TimeoutError, subprocess.TimeoutExpired)):
        pending_config.pending()


def test_codex_model_notice_per_config(tmp_path, monkeypatch, capsys):
    from ai_config import remember_hosts
    from ai_config.commands import status

    monkeypatch.setattr(remember_hosts, "codex_homes", lambda: [tmp_path, tmp_path])
    monkeypatch.setattr(status._TOOLS["codex"], "stage_projection", lambda _: None)
    monkeypatch.setattr(status, "_report_shared_hook_projection", lambda _: False)
    config = tmp_path / "config.toml"
    cache = tmp_path / "models_cache.json"
    config.write_text('model = "old"', encoding="utf-8")
    cache.write_text('{"models":[{"slug":"hidden","visibility":"hide","priority":0},'
                     '{"slug":"old","visibility":"list","priority":2},'
                     '{"slug":"first","visibility":"list","priority":1}]}', encoding="utf-8")
    status.status_tool("codex")
    assert capsys.readouterr().out.count("這台用 old，清單排第一的是 first") == 1
    for data in ("bad", "null", '{"models":42}'):
        cache.write_text(data, encoding="utf-8")
        status.status_tool("codex")
        assert "/model" not in capsys.readouterr().out
