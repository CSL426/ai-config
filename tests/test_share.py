"""Behaviour tests for `ai-config share` — copying a Claude-side skill
(plain ~/.claude/skills/ or an installed plugin's marketplace copy) into
the repo's claude/shared/ projection area."""

from pathlib import Path

from test_apply_projection import copy_runtime_files, run_ai_config, write


def make_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    repo_dir.mkdir()
    home_dir.mkdir()
    copy_runtime_files(repo_dir)
    (repo_dir / "claude").mkdir(exist_ok=True)
    return repo_dir, home_dir


def test_share_copies_plain_claude_skill(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(home_dir / ".claude/skills/wiki/SKILL.md", "# wiki\n")
    write(home_dir / ".claude/skills/wiki/references/api.md", "api\n")
    write(home_dir / ".claude/skills/wiki/notes.txt", "not synced\n")

    result = run_ai_config(repo_dir, home_dir, "share", "wiki")

    assert result.returncode == 0, result.stderr + result.stdout
    dest = repo_dir / "claude/shared/both/wiki"
    assert (dest / "SKILL.md").read_text() == "# wiki\n"
    assert (dest / "references/api.md").is_file()
    # 與 shared 同步規則一致:SKILL.md/examples/references/scripts/agents 以外不搬
    assert not (dest / "notes.txt").exists()


def test_share_finds_plugin_marketplace_skill(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(
        home_dir / ".claude/plugins/marketplaces/community/eli5/skills/eli5/SKILL.md",
        "# eli5\n",
    )

    result = run_ai_config(repo_dir, home_dir, "share", "eli5")

    assert result.returncode == 0, result.stderr + result.stdout
    assert (repo_dir / "claude/shared/both/eli5/SKILL.md").read_text() == "# eli5\n"


def test_share_to_target_and_replaces_existing(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(home_dir / ".claude/skills/wiki/SKILL.md", "# v2\n")
    write(repo_dir / "claude/shared/codex/wiki/SKILL.md", "# v1\n")
    write(repo_dir / "claude/shared/codex/wiki/stale.md", "old\n")

    result = run_ai_config(repo_dir, home_dir, "share", "wiki", "--to", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    dest = repo_dir / "claude/shared/codex/wiki"
    assert (dest / "SKILL.md").read_text() == "# v2\n"
    assert not (dest / "stale.md").exists()
    assert not (repo_dir / "claude/shared/both/wiki").exists()


def test_share_rejects_unknown_skill_target_and_usage(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(home_dir / ".claude/skills/wiki/SKILL.md", "# wiki\n")

    assert run_ai_config(repo_dir, home_dir, "share", "nope").returncode == 1
    assert (
        run_ai_config(
            repo_dir, home_dir, "share", "wiki", "--to", "vim"
        ).returncode
        == 1
    )
    assert run_ai_config(repo_dir, home_dir, "share").returncode == 1


def test_gather_refreshes_the_both_copy_of_a_claude_skill(tmp_path: Path) -> None:
    # 共用副本的投射順序在 claude/skills 之後:舊快照會蓋掉新版,Codex 與 agy 一直讀到舊的
    repo_dir, home_dir = make_repo(tmp_path)
    skill = "---\nname: wiki\ndescription: d\n---\n"
    write(repo_dir / "claude/skills/wiki/SKILL.md", skill + "v1\n")
    write(repo_dir / "claude/shared/both/wiki/SKILL.md", skill + "v1\n")
    write(repo_dir / "claude/shared/both/wiki/references/old.md", "old\n")
    # shared/codex、shared/agy 是刻意改寫過的版本,不能被收集蓋掉
    write(repo_dir / "claude/shared/codex/wiki/SKILL.md", skill + "codex variant\n")
    write(home_dir / ".claude/skills/wiki/SKILL.md", skill + "v2\n")
    write(home_dir / ".claude/skills/wiki/references/new.md", "new\n")

    result = run_ai_config(repo_dir, home_dir, "init", "claude")

    assert result.returncode == 0, result.stderr + result.stdout
    both = repo_dir / "claude/shared/both/wiki"
    assert (both / "SKILL.md").read_text() == skill + "v2\n"
    assert (both / "references/new.md").is_file()
    assert not (both / "references/old.md").exists()
    variant = repo_dir / "claude/shared/codex/wiki/SKILL.md"
    assert variant.read_text() == skill + "codex variant\n"

    applied = run_ai_config(repo_dir, home_dir, "apply", "agy", "--category", "skills")
    assert applied.returncode == 0, applied.stderr + applied.stdout
    live = home_dir / ".gemini/config/skills/wiki/SKILL.md"
    assert "v2" in live.read_text()


def test_gather_leaves_both_copies_of_plugin_skills_alone(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/shared/both/eli5/SKILL.md", "# eli5\n")
    write(home_dir / ".claude/skills/wiki/SKILL.md", "# wiki\n")

    result = run_ai_config(repo_dir, home_dir, "init", "claude")

    assert result.returncode == 0, result.stderr + result.stdout
    assert (repo_dir / "claude/shared/both/eli5/SKILL.md").read_text() == "# eli5\n"
