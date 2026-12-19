"""Claude Code's own skills/synced/ cache is not ours to store or delete."""

from pathlib import Path

import pytest
from test_apply_projection import write

from ai_config import paths
from ai_config.fsops import mirror_dir, overlay_dir_to_stage
from ai_config.paths import CLAUDE_VENDOR_SKILL_DIRS


def _skills(root: Path) -> Path:
    write(root / "mine/SKILL.md", "user skill\n")
    # Claude Code downloads these itself and refreshes them on its own.
    write(root / "synced/abc-123/pdf/SKILL.md", "first-party skill\n")
    # 它換掉的舊版搬進自己的回收桶
    write(root / ".trash/1791256041835-224080-9KVZoc/pdf/SKILL.md", "replaced\n")
    return root


def test_mirror_leaves_the_vendor_cache_out_of_the_repo(tmp_path: Path) -> None:
    live = _skills(tmp_path / "live")
    repo = tmp_path / "repo"

    mirror_dir(live, repo, exclude_dir_names=CLAUDE_VENDOR_SKILL_DIRS)

    assert (repo / "mine/SKILL.md").is_file()
    assert not (repo / "synced").exists()
    assert not (repo / ".trash").exists()


def test_mirror_never_deletes_the_live_cache(tmp_path: Path) -> None:
    """apply mirrors exactly, so an unexcluded cache would be wiped."""
    live = _skills(tmp_path / "live")
    repo = tmp_path / "repo"
    write(repo / "mine/SKILL.md", "user skill\n")

    mirror_dir(repo, live, exclude_dir_names=CLAUDE_VENDOR_SKILL_DIRS)

    assert (live / "synced/abc-123/pdf/SKILL.md").is_file()
    assert (live / ".trash/1791256041835-224080-9KVZoc/pdf/SKILL.md").is_file()


def test_stage_overlay_skips_it_too(tmp_path: Path) -> None:
    live = _skills(tmp_path / "live")
    stage = tmp_path / "stage"

    overlay_dir_to_stage(live, stage, exclude_dir_names=CLAUDE_VENDOR_SKILL_DIRS)

    assert (stage / "mine/SKILL.md").is_file()
    assert not (stage / "synced").exists()


def test_status_does_not_offer_to_remove_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config.commands import status as command

    live = tmp_path / "home"
    stage = tmp_path / "repo"
    _skills(live / "skills")
    write(stage / "skills/mine/SKILL.md", "user skill\n")
    monkeypatch.setattr(paths, "CLAUDE_HOME", live)

    removals = command._planned_removals("claude", stage, live)

    assert all(
        "synced" not in path.as_posix() and ".trash" not in path.as_posix() for path in removals
    ), removals


def test_an_unknown_live_skill_dir_is_named(tmp_path: Path) -> None:
    """The next vendor cache should surface in status, not in apply's deletions."""
    from ai_config.skills import vendor_skill_candidates

    live = tmp_path / "live"
    repo = tmp_path / "repo"
    write(live / "mine/SKILL.md", "user skill\n")
    write(live / "synced/abc/pdf/SKILL.md", "first-party\n")
    write(live / ".trash/1791256041835-224080-9KVZoc/pdf/SKILL.md", "replaced\n")
    write(live / "some-other-vendor/cache/SKILL.md", "not ours\n")
    write(repo / "mine/SKILL.md", "user skill\n")

    found = vendor_skill_candidates(live, repo, CLAUDE_VENDOR_SKILL_DIRS)

    # 已排除的不報,repo 有的不報,只剩真正沒人認得的那個
    assert found == ["some-other-vendor"]


def test_nothing_unknown_reports_nothing(tmp_path: Path) -> None:
    from ai_config.skills import vendor_skill_candidates

    live = tmp_path / "live"
    repo = tmp_path / "repo"
    write(live / "mine/SKILL.md", "user skill\n")
    write(live / "synced/abc/pdf/SKILL.md", "first-party\n")
    write(repo / "mine/SKILL.md", "user skill\n")

    assert vendor_skill_candidates(live, repo, CLAUDE_VENDOR_SKILL_DIRS) == []


def test_a_missing_live_store_is_not_an_error(tmp_path: Path) -> None:
    from ai_config.skills import vendor_skill_candidates

    assert vendor_skill_candidates(tmp_path / "nope", tmp_path, frozenset()) == []


# ─── skills the user also put on claude.ai ────────────────────────────

_BUCKET = "org-1_account-1"


def _sync_from_account(home: Path, skills: "dict[str, str]", *, bucket: str = _BUCKET) -> Path:
    """Lay out skills/synced/ the way Claude Code 2.1.353 does; name -> source."""
    import json

    synced = home / ".claude/skills/synced"
    folder = synced / bucket
    for name in skills:
        write(folder / name / "SKILL.md", f"---\nname: {name}\n---\nfrom claude.ai\n")
    write(
        folder / "manifest.json",
        json.dumps({
            "lastUpdated": 1,
            "skills": [
                {"skillId": f"id-{name}", "name": name, "description": "", "source": source,
                 "updatedAt": "2026-12-19T00:00:00Z"}
                for name, source in skills.items()
            ],
        }),
    )
    write(synced / f".bucket-{bucket}", "")
    return folder


def test_the_users_own_synced_skills_are_named(tmp_path: Path) -> None:
    from ai_config.claude_synced import synced_skill_names

    _sync_from_account(tmp_path, {"mine": "plugin", "pdf": "anthropic", "docs": "anthropic-example"})

    # Anthropic 自己的技能跟 repo 裡同名的是不同的技能,不能拿來頂替
    assert synced_skill_names(tmp_path / ".claude") == {"mine"}


def test_no_synced_folder_means_nothing_is_synced(tmp_path: Path) -> None:
    from ai_config.claude_synced import synced_skill_names

    assert synced_skill_names(tmp_path / ".claude") == frozenset()


def test_switching_sync_off_ignores_what_is_left_on_disk(tmp_path: Path) -> None:
    from ai_config.claude_synced import synced_skill_names

    _sync_from_account(tmp_path, {"mine": "plugin"})
    write(tmp_path / ".claude/settings.json", '{"syncClaudeAiSkills": false}\n')

    assert synced_skill_names(tmp_path / ".claude") == frozenset()


def test_a_listed_skill_that_is_not_downloaded_does_not_count(tmp_path: Path) -> None:
    import shutil

    from ai_config.claude_synced import synced_skill_names

    folder = _sync_from_account(tmp_path, {"mine": "plugin", "later": "plugin"})
    shutil.rmtree(folder / "later")

    assert synced_skill_names(tmp_path / ".claude") == {"mine"}


def test_a_manifest_being_written_for_the_first_time_is_not_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config.claude_synced import synced_skill_names

    folder = _sync_from_account(tmp_path, {"mine": "plugin"})
    (folder / "manifest.json").unlink()

    assert synced_skill_names(tmp_path / ".claude") == frozenset()
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("manifest", [
    "not json",
    "[]",
    '{"skills": {"mine": {}}}',
    '{"skills": [{"name": "mine"}]}',
    '{"skills": [{"name": "../escape", "source": "plugin"}]}',
    '{"skills": [{"name": ".hidden", "source": "plugin"}]}',
    '{"skills": ["mine"]}',
])
def test_an_unexpected_manifest_installs_everything(
    tmp_path: Path, manifest: str, capsys: pytest.CaptureFixture[str],
) -> None:
    """A format change must cost a duplicate listing, never a missing skill."""
    from ai_config.claude_synced import synced_skill_names

    folder = _sync_from_account(tmp_path, {"mine": "plugin"})
    (folder / "manifest.json").write_text(manifest, encoding="utf-8")

    assert synced_skill_names(tmp_path / ".claude") == frozenset()
    assert "manifest.json" in capsys.readouterr().out


def test_a_folder_left_from_another_account_is_skipped(tmp_path: Path) -> None:
    from ai_config.claude_synced import synced_skill_names

    _sync_from_account(tmp_path, {"old": "plugin"}, bucket="org-1_old-account")
    (tmp_path / ".claude/skills/synced/.bucket-org-1_old-account").unlink()
    _sync_from_account(tmp_path, {"mine": "plugin"})

    assert synced_skill_names(tmp_path / ".claude") == {"mine"}


def test_top_name_exclusion_does_not_reach_nested_folders(tmp_path: Path) -> None:
    """A skill called "scripts" must not hide every other skill's scripts/."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    write(src / "scripts/SKILL.md", "skill named scripts\n")
    write(src / "other/scripts/run.sh", "echo\n")
    write(dst / "scripts/SKILL.md", "kept\n")

    mirror_dir(src, dst, exclude_top_names=frozenset({"scripts"}))

    assert (dst / "other/scripts/run.sh").is_file()
    assert (dst / "scripts/SKILL.md").read_text(encoding="utf-8") == "kept\n"


def _repo_with_skills(tmp_path: Path) -> "tuple[Path, Path]":
    from test_apply_projection import copy_runtime_files

    repo_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    repo_dir.mkdir()
    home_dir.mkdir()
    copy_runtime_files(repo_dir)
    write(repo_dir / "claude/CLAUDE.md", "instructions\n")
    for name in ("local-only", "on-account", "pdf"):
        write(
            repo_dir / f"claude/skills/{name}/SKILL.md",
            f"---\nname: {name}\ndescription: {name}\n---\nfrom the repository\n",
        )
    # 上一次 apply 裝過的那份,帳號開始同步之後要收掉
    write(home_dir / ".claude/skills/on-account/SKILL.md", "installed earlier\n")
    _sync_from_account(home_dir, {"on-account": "plugin", "pdf": "anthropic"})
    return repo_dir, home_dir


def test_apply_leaves_the_claude_copy_to_claude_ai(tmp_path: Path) -> None:
    from test_apply_projection import run_ai_config

    repo_dir, home_dir = _repo_with_skills(tmp_path)

    result = run_ai_config(repo_dir, home_dir, "apply", "all")

    assert result.returncode == 0, result.stderr + result.stdout
    skills = home_dir / ".claude/skills"
    assert not (skills / "on-account").exists()
    assert (skills / "local-only/SKILL.md").is_file()
    # 跟 Anthropic 技能同名的照裝
    assert (skills / "pdf/SKILL.md").is_file()
    assert (skills / f"synced/{_BUCKET}/on-account/SKILL.md").is_file()
    # Codex 和 agy 看不到 claude.ai 的技能
    assert (home_dir / ".agents/skills/on-account/SKILL.md").is_file()
    assert (home_dir / ".gemini/antigravity-cli/skills/on-account/SKILL.md").is_file()
    assert "on-account" in result.stdout


def test_status_explains_instead_of_offering_to_install(tmp_path: Path) -> None:
    from test_apply_projection import run_ai_config

    repo_dir, home_dir = _repo_with_skills(tmp_path)
    assert run_ai_config(repo_dir, home_dir, "apply", "all").returncode == 0

    result = run_ai_config(repo_dir, home_dir, "status", "claude")

    assert result.returncode == 0, result.stderr + result.stdout
    assert "claude.ai" in result.stdout
    assert "on-account" in result.stdout
    assert "skills/on-account/SKILL.md" not in result.stdout


def test_init_keeps_the_skill_in_the_repository(tmp_path: Path) -> None:
    from test_apply_projection import run_ai_config

    repo_dir, home_dir = _repo_with_skills(tmp_path)
    assert run_ai_config(repo_dir, home_dir, "apply", "all").returncode == 0

    result = run_ai_config(repo_dir, home_dir, "init", "claude")

    assert result.returncode == 0, result.stderr + result.stdout
    assert (repo_dir / "claude/skills/on-account/SKILL.md").is_file()


def test_turning_it_off_on_claude_ai_brings_the_local_copy_back(tmp_path: Path) -> None:
    import shutil

    from test_apply_projection import run_ai_config

    repo_dir, home_dir = _repo_with_skills(tmp_path)
    assert run_ai_config(repo_dir, home_dir, "apply", "all").returncode == 0
    # 使用者在 claude.ai 關掉它,Claude Code 下次啟動就拿掉
    shutil.rmtree(home_dir / ".claude/skills/synced")
    _sync_from_account(home_dir, {"pdf": "anthropic"})

    # 這時 live 兩份都沒有;init 先跑也不能當成使用者刪掉
    gathered = run_ai_config(repo_dir, home_dir, "init", "claude")
    assert gathered.returncode == 0, gathered.stderr + gathered.stdout
    assert (repo_dir / "claude/skills/on-account/SKILL.md").is_file()

    applied = run_ai_config(repo_dir, home_dir, "apply", "all")

    assert applied.returncode == 0, applied.stderr + applied.stdout
    assert (home_dir / ".claude/skills/on-account/SKILL.md").is_file()


def test_a_skill_deleted_locally_still_leaves_the_repository(tmp_path: Path) -> None:
    """The record protects only what apply left out, not every deletion."""
    import shutil

    from test_apply_projection import run_ai_config

    repo_dir, home_dir = _repo_with_skills(tmp_path)
    assert run_ai_config(repo_dir, home_dir, "apply", "all").returncode == 0
    shutil.rmtree(home_dir / ".claude/skills/local-only")

    result = run_ai_config(repo_dir, home_dir, "init", "claude")

    assert result.returncode == 0, result.stderr + result.stdout
    assert not (repo_dir / "claude/skills/local-only").exists()
    assert (repo_dir / "claude/skills/on-account/SKILL.md").is_file()


def test_the_repositorys_sync_switch_is_the_one_applied(tmp_path: Path) -> None:
    """apply writes the repository's settings.json, so its value wins."""
    import json

    from ai_config.claude_synced import shadowed_repo_skills

    home = tmp_path / "home"
    _sync_from_account(home, {"on-account": "plugin"})
    repo_skills = tmp_path / "repo/claude/skills"
    write(repo_skills / "on-account/SKILL.md", "x\n")
    claude_home = home / ".claude"

    assert shadowed_repo_skills(repo_skills, claude_home) == ["on-account"]
    write(repo_skills.parent / "settings.json", json.dumps({"syncClaudeAiSkills": False}))
    assert shadowed_repo_skills(repo_skills, claude_home) == []
    write(claude_home / "settings.json", json.dumps({"syncClaudeAiSkills": False}))
    write(repo_skills.parent / "settings.json", json.dumps({"syncClaudeAiSkills": True}))
    assert shadowed_repo_skills(repo_skills, claude_home) == ["on-account"]


def test_the_record_belongs_to_one_repository(tmp_path: Path, monkeypatch) -> None:
    from ai_config import claude_synced, paths

    monkeypatch.setattr(paths, "SCRIPT_DIR", tmp_path / "first")
    claude_synced.record_left_out(["on-account"])
    assert claude_synced.recorded_left_out() == {"on-account"}

    monkeypatch.setattr(paths, "SCRIPT_DIR", tmp_path / "second")
    assert claude_synced.recorded_left_out() == frozenset()


def test_a_relative_state_home_is_not_used(tmp_path: Path, monkeypatch) -> None:
    from ai_config import claude_synced, paths

    monkeypatch.setenv("XDG_STATE_HOME", "relative/state")
    monkeypatch.setattr(paths, "HOME", tmp_path)
    assert claude_synced._record_path() == tmp_path / ".local/state/acg/claude-synced-skills.json"


def test_a_record_that_cannot_be_written_only_warns(tmp_path: Path, monkeypatch, capsys) -> None:
    import os

    from ai_config import claude_synced

    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    # 狀態資料夾被換成連結:不跟過去寫
    (tmp_path / "elsewhere").mkdir()
    state.mkdir()
    os.symlink(tmp_path / "elsewhere", state / "acg")

    claude_synced.record_left_out(["on-account"])

    assert not (tmp_path / "elsewhere/claude-synced-skills.json").exists()
    captured = capsys.readouterr()
    assert "init claude" in captured.out + captured.err


def test_init_says_a_local_edit_of_a_synced_skill_is_not_gathered(tmp_path: Path) -> None:
    from test_apply_projection import run_ai_config

    repo_dir, home_dir = _repo_with_skills(tmp_path)
    assert run_ai_config(repo_dir, home_dir, "apply", "all").returncode == 0
    write(home_dir / ".claude/skills/on-account/SKILL.md", "edited by hand\n")

    result = run_ai_config(repo_dir, home_dir, "init", "claude")

    assert result.returncode == 0, result.stderr + result.stdout
    assert "on-account" in result.stdout + result.stderr
    assert "from the repository" in (repo_dir / "claude/skills/on-account/SKILL.md").read_text()
