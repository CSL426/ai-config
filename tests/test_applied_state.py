"""What the home page and push know about where this machine stands."""

import subprocess
import time
from pathlib import Path

import pytest

from ai_config import applied_state, paths
from ai_config.gui_api import GuiApi


def _repo(root: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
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
