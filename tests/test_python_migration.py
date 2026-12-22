import hashlib
import os
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest
from accept_test_helpers import run_accepting
from test_apply_projection import copy_runtime_files, run_ai_config, write


def make_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo_dir = tmp_path / "repo"
    home_dir = tmp_path / "home"
    repo_dir.mkdir()
    home_dir.mkdir()
    copy_runtime_files(repo_dir)
    return repo_dir, home_dir


def test_incomplete_quote_uses_ps1_rewrite_and_name_fallback(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    write(
        repo_dir / "claude/agents/demo.md",
        "---\nname: demo\ndescription: \"unfinished\n---\nBody.\n",
    )

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    normalized = (home_dir / ".agents/skills/demo/SKILL.md").read_text()
    assert "description: >-\n  \"unfinished\n" in normalized
    assert "  short-description: 'demo'\n" in normalized


def test_short_description_stays_inside_existing_metadata(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    write(
        repo_dir / "claude/agents/demo.md",
        "---\nname: demo\ndescription: Demo skill.\nmetadata:\n"
        "  owner: team\nlicense: MIT\n---\nBody.\n",
    )

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    normalized = (home_dir / ".agents/skills/demo/SKILL.md").read_text()
    assert (
        "metadata:\n  owner: team\n  short-description: 'Demo skill'\nlicense: MIT\n"
        in normalized
    )


def test_frontmatter_uses_ps1_scalar_and_normalizes_newlines(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    agent = repo_dir / "claude/agents/bare-agent.md"
    agent.parent.mkdir(parents=True)
    agent.write_bytes(b"# Bare Agent\r\n\r\nDoes things.\r\n")

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    skill = (home_dir / ".agents/skills/bare-agent/SKILL.md").read_bytes()
    assert b"name: 'Bare Agent'\n" in skill
    assert b"\r" not in skill


def test_invalid_frontmatter_fails_before_live_mutation(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "new instructions\n")
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    write(repo_dir / "claude/agents/broken.md", "---\nname: broken\n")
    write(home_dir / ".claude/CLAUDE.md", "old instructions\n")

    result = run_ai_config(repo_dir, home_dir, "apply", "all")

    assert result.returncode == 1
    assert (home_dir / ".claude/CLAUDE.md").read_text() == "old instructions\n"
    assert not (home_dir / ".ai-config-backup").exists()


def test_backup_prune_preserves_foreign_and_incomplete_dirs(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "new instructions\n")
    write(home_dir / ".claude/CLAUDE.md", "old instructions\n")
    backup_root = home_dir / ".ai-config-backup"
    write(backup_root / "foreign/keep.txt", "foreign\n")
    write(backup_root / "2020-01-01-000000000/keep.txt", "incomplete\n")
    for index in range(6):
        snapshot = backup_root / f"2020-01-02-00000{index}000"
        write(snapshot / ".ai-config-backup-owned", "ai-config-backup-v1\n")

    result = run_ai_config(repo_dir, home_dir, "apply", "claude")

    assert result.returncode == 0, result.stderr + result.stdout
    assert (backup_root / "foreign/keep.txt").read_text() == "foreign\n"
    assert (backup_root / "2020-01-01-000000000/keep.txt").read_text() == "incomplete\n"
    completed = [
        path
        for path in backup_root.iterdir()
        if path.is_dir() and (path / ".ai-config-backup-owned").is_file()
    ]
    assert len(completed) == 5


def test_skill_supporting_scripts_and_agents_are_projected(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    skill = repo_dir / "claude/shared/both/demo"
    write(skill / "SKILL.md", "---\nname: demo\ndescription: Demo.\n---\n")
    write(skill / "scripts/run.py", "print('ok')\n")
    write(skill / "agents/reviewer.md", "review\n")

    result = run_accepting(partial(run_ai_config, repo_dir, home_dir), "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    projected = home_dir / ".agents/skills/demo"
    assert (projected / "scripts/run.py").is_file()
    assert (projected / "agents/reviewer.md").is_file()


def test_status_parses_quoted_crlf_mirror_metadata(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    write(home_dir / ".codex/config.toml", 'model = "gpt-5"\n')
    source = home_dir / "source one.md"
    write(source, "matching source\n")
    source_hash = (
        hashlib.sha256(
            source.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        )
        .hexdigest()
        .upper()
    )
    skill = repo_dir / "claude/shared/both/demo/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_bytes(
        b"---\r\n"
        b"name: demo\r\n"
        b"description: Demo.\r\n"
        b"metadata:\r\n"
        b'  mirror-of: "~/source one.md"\r\n'
        + f'  mirror-hash: "{source_hash}"\r\n'.encode()
        + b"---\r\nBody.\r\n"
    )

    result = run_ai_config(repo_dir, home_dir, "status", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    assert "All 1 mirrored shared skills up to date" in result.stdout


def test_status_codex_normalizes_crlf_on_both_sides(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    repo_config = repo_dir / "codex/config.toml"
    repo_config.parent.mkdir(parents=True)
    repo_config.write_bytes(b'model = "same"\r\n\r\n[features]\r\nsearch = true\r\n')
    live_config = home_dir / ".codex/config.toml"
    live_config.parent.mkdir(parents=True)
    live_config.write_bytes(
        b'model = "same"\r\n\r\n'
        b'[projects."C:/local"]\r\ntrust_level = "trusted"\r\n\r\n'
        b'[features]\r\nsearch = true\r\n'
    )

    result = run_ai_config(repo_dir, home_dir, "status", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    assert "No differences found" in result.stdout
    assert "~ config.toml" not in result.stdout


def test_init_codex_excludes_machine_local_notify(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    (repo_dir / "claude").mkdir()
    write(
        home_dir / ".codex/config.toml",
        'personality = "gpt-5"\n'
        'notify = ["C:/runtime/codex-computer-use.exe", "turn-ended"]\n\n'
        "[features]\nsearch = true\n",
    )

    result = run_ai_config(repo_dir, home_dir, "init", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    assert (repo_dir / "codex/config.toml").read_text() == (
        'personality = "gpt-5"\n\n[features]\nsearch = true\n'
    )


def test_status_codex_ignores_machine_local_notify(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(
        repo_dir / "codex/config.toml",
        'model = "gpt-5"\n\n[features]\nsearch = true\n',
    )
    write(
        home_dir / ".codex/config.toml",
        'model = "gpt-5"\n'
        'notify = ["/opt/codex-computer-use", "turn-ended"]\n\n'
        "[features]\nsearch = true\n",
    )

    result = run_ai_config(repo_dir, home_dir, "status", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    assert "No differences found" in result.stdout
    assert "~ config.toml" not in result.stdout


def test_apply_codex_preserves_live_notify_and_projects(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(
        repo_dir / "codex/config.toml",
        'personality = "shared"\n'
        'notify = ["C:/stale/runtime.exe", "turn-ended"]\n\n'
        "[features]\nsearch = true\n",
    )
    write(
        home_dir / ".codex/config.toml",
        'personality = "local"\n'
        'notify = ["/opt/live/runtime", "turn-ended"]\n\n'
        '[projects."/srv/work"]\ntrust_level = "trusted"\n',
    )

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    config = (home_dir / ".codex/config.toml").read_text()
    assert 'personality = "shared"' in config
    assert 'notify = ["/opt/live/runtime", "turn-ended"]' in config
    assert "C:/stale/runtime.exe" not in config
    assert '[projects."/srv/work"]' in config
    assert 'trust_level = "trusted"' in config


def test_apply_codex_preserves_codex_managed_plugin_blocks(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(
        repo_dir / "codex/config.toml",
        'personality = "shared"\n\n'
        '[plugins."github@openai-curated"]\nenabled = true\n\n'
        '[plugins."stale@openai-bundled"]\nenabled = true\n',
    )
    write(
        home_dir / ".codex/config.toml",
        'personality = "local"\n\n'
        '[plugins."pdf@openai-primary-runtime"]\nenabled = true\n\n'
        '[plugins."browser@openai-bundled"]\nenabled = true\n\n'
        '[plugins."lingering@openai-curated"]\nenabled = true\n',
    )

    result = run_accepting(partial(run_ai_config, repo_dir, home_dir), "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    config = (home_dir / ".codex/config.toml").read_text()
    assert 'personality = "shared"' in config
    assert '[plugins."github@openai-curated"]' in config
    # 機器本地的 Codex 內建外掛留下;repo 裡誤入的內建外掛區塊不會被帶出來
    assert '[plugins."pdf@openai-primary-runtime"]' in config
    assert '[plugins."browser@openai-bundled"]' in config
    assert "stale@openai-bundled" not in config
    # 手動裝的外掛仍由 repo 決定
    assert "lingering@openai-curated" not in config


def test_apply_codex_filters_repo_notify_from_fresh_copy(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(
        repo_dir / "codex/config.toml",
        'personality = "shared"\n'
        'notify = ["C:/stale/runtime.exe", "turn-ended"]\n',
    )

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    assert (home_dir / ".codex/config.toml").read_text() == 'personality = "shared"\n'


def test_apply_rejects_symlink_destination_before_backup(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "new instructions\n")
    external = tmp_path / "external.md"
    write(external, "external\n")
    live = home_dir / ".claude/CLAUDE.md"
    live.parent.mkdir(parents=True)
    live.symlink_to(external)

    result = run_ai_config(repo_dir, home_dir, "apply", "claude")

    assert result.returncode == 1
    assert "Refusing reparse point" in result.stderr + result.stdout
    assert external.read_text() == "external\n"
    assert not (home_dir / ".ai-config-backup").exists()


def test_apply_rejects_symlink_source_before_live_mutation(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "new instructions\n")
    external = tmp_path / "external-rule.md"
    write(external, "external\n")
    rule = repo_dir / "claude/rules/external.md"
    rule.parent.mkdir(parents=True)
    rule.symlink_to(external)
    write(home_dir / ".claude/CLAUDE.md", "old instructions\n")

    result = run_ai_config(repo_dir, home_dir, "apply", "claude")

    assert result.returncode == 1
    assert "Refusing reparse point" in result.stderr + result.stdout
    assert (home_dir / ".claude/CLAUDE.md").read_text() == "old instructions\n"
    assert not (home_dir / ".ai-config-backup").exists()


def test_manifest_traversal_cannot_prune_outside_skills(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    write(
        repo_dir / "claude/shared/both/demo/SKILL.md",
        "---\nname: demo\ndescription: Demo.\n---\n",
    )
    skills = home_dir / ".agents/skills"
    write(skills / ".ai-config-managed", "../../outside\n")
    outside = home_dir / "outside/keep.txt"
    write(outside, "keep\n")

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    assert "Ignoring unsafe managed skill name" in result.stdout
    assert outside.read_text() == "keep\n"


def test_large_skills_keep_single_frontmatter_and_remain_idempotent(
    tmp_path: Path,
) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    large_body = "x" * 70_000
    write(
        repo_dir / "claude/shared/both/existing/SKILL.md",
        "---\nname: existing\ndescription: Existing.\n---\n" + large_body + "\n",
    )
    write(
        repo_dir / "claude/shared/both/generated/SKILL.md",
        "# Generated\n\n" + large_body + "\n",
    )

    first = run_ai_config(repo_dir, home_dir, "apply", "codex")
    second = run_ai_config(repo_dir, home_dir, "apply", "codex")
    status = run_ai_config(repo_dir, home_dir, "status", "codex")

    assert first.returncode == 0, first.stderr + first.stdout
    assert second.returncode == 0, second.stderr + second.stdout
    assert status.returncode == 0, status.stderr + status.stdout
    assert "No differences found" in status.stdout
    for name in ("existing", "generated"):
        content = (home_dir / f".agents/skills/{name}/SKILL.md").read_text()
        assert content.splitlines().count("---") == 2
        assert large_body in content


def test_windows_path_identity_normalizes_junction_namespace_prefixes() -> None:
    code = r"""
from ai_config.links import _normalize_windows_path_text

assert _normalize_windows_path_text(r"\\?\C:\Users\demo\rules") == (
    _normalize_windows_path_text(r"C:\Users\demo\rules")
)
assert _normalize_windows_path_text(r"\\?\UNC\server\share\skills") == (
    _normalize_windows_path_text(r"\\server\share\skills")
)
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_mirror_deletion_failure_is_reported_with_backup(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "new instructions\n")
    write(repo_dir / "claude/rules/current.md", "current\n")
    write(home_dir / ".claude/CLAUDE.md", "old instructions\n")
    write(home_dir / ".claude/rules/stale/file.md", "stale\n")
    fsops = repo_dir / "ai_config/fsops.py"
    source = fsops.read_text(encoding="utf-8")
    anchor = "                shutil.rmtree(item)\n"
    assert source.count(anchor) == 1
    fsops.write_text(
        source.replace(
            anchor,
            "                raise RuntimeError('Injected mirror deletion failure')\n",
        ),
        encoding="utf-8",
    )

    result = run_ai_config(repo_dir, home_dir, "apply", "claude")

    assert result.returncode == 1
    output = result.stderr + result.stdout
    assert "Injected mirror deletion failure" in output
    assert "Restore from backup if needed" in output
    snapshots = [
        path
        for path in (home_dir / ".ai-config-backup").iterdir()
        if (path / ".ai-config-backup-owned").is_file()
    ]
    assert len(snapshots) == 1
    assert (
        snapshots[0] / "claude/rules/stale/file.md"
    ).read_text() == "stale\n"


def test_status_previews_exact_mirror_deletions(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/rules/current.md", "current\n")
    write(home_dir / ".claude/rules/current.md", "current\n")
    write(home_dir / ".claude/rules/stale.md", "stale\n")
    write(home_dir / ".claude/rules/.credentials.json", "live secret\n")

    status = run_ai_config(repo_dir, home_dir, "status", "claude")

    assert status.returncode == 0, status.stderr + status.stdout
    assert "rules/stale.md" in status.stdout
    assert "only in live; apply removes" in status.stdout
    assert ".credentials.json" not in status.stdout
    assert "No differences found" not in status.stdout


def test_status_previews_only_managed_skill_deletions(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    for name in ("current", "removed"):
        write(
            repo_dir / f"codex/skills/{name}/SKILL.md",
            f"---\nname: {name}\ndescription: Test.\n---\n",
        )
    first = run_ai_config(repo_dir, home_dir, "apply", "codex")
    assert first.returncode == 0, first.stderr + first.stdout
    skills = home_dir / ".agents/skills"
    (repo_dir / "codex/skills/removed/SKILL.md").unlink()
    (repo_dir / "codex/skills/removed").rmdir()
    write(skills / "current/stale.md", "stale\n")
    write(skills / "current/.credentials.json", "live secret\n")
    write(skills / "hand-installed/SKILL.md", "hand installed\n")

    status = run_ai_config(repo_dir, home_dir, "status", "codex")

    assert status.returncode == 0, status.stderr + status.stdout
    assert "skills/current/stale.md" in status.stdout
    assert "skills/removed" in status.stdout
    assert ".credentials.json" not in status.stdout
    # A hand-installed skill is never previewed as a deletion; it is only
    # reported, separately, under the unmanaged-skills heading.
    deletions, _, unmanaged = status.stdout.partition("Unmanaged skills")
    assert "hand-installed" not in deletions
    assert "hand-installed" in unmanaged


def test_init_all_preflights_every_tool_before_repo_mutation(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "repo instructions\n")
    write(home_dir / ".claude/CLAUDE.md", "live instructions\n")

    result = run_ai_config(repo_dir, home_dir, "init", "all")

    assert result.returncode == 1
    assert "Codex config directory not found" in result.stderr + result.stdout
    assert (
        repo_dir / "claude/CLAUDE.md"
    ).read_text() == "repo instructions\n"


def test_status_reports_repo_and_live_mtime_order(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    repo_file = repo_dir / "claude/CLAUDE.md"
    live_file = home_dir / ".claude/CLAUDE.md"
    write(repo_file, "repo instructions\n")
    write(live_file, "live instructions\n")
    os.utime(repo_file, (1_700_000_000, 1_700_000_000))
    os.utime(live_file, (1_800_000_000, 1_800_000_000))

    result = run_ai_config(repo_dir, home_dir, "status", "claude")

    assert result.returncode == 0, result.stderr + result.stdout
    assert "mtime hint: live newer" in result.stdout
    assert "repo 2023-" in result.stdout
    assert "live 2027-" in result.stdout


def test_apply_preserves_source_mtime_for_generated_skill(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "codex/config.toml", 'model = "test"\n')
    agent = repo_dir / "claude/agents/demo.md"
    write(agent, "# Demo\n\nBody.\n")
    expected_mtime_ns = 1_700_000_000_123_456_789
    os.utime(agent, ns=(expected_mtime_ns, expected_mtime_ns))
    source_mtime_ns = agent.stat().st_mtime_ns

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    projected = home_dir / ".agents/skills/demo/SKILL.md"
    assert projected.stat().st_mtime_ns == source_mtime_ns


@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_apply_codex_accepts_direct_shared_agents_link(
    tmp_path: Path,
    relative: bool,
) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "repo instructions\n")
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    target = home_dir / ".claude/CLAUDE.md"
    write(target, "old instructions\n")
    agents = home_dir / ".codex/AGENTS.md"
    agents.parent.mkdir(parents=True)
    link_target = Path("../.claude/CLAUDE.md") if relative else target
    agents.symlink_to(link_target)

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    assert agents.is_symlink()
    assert target.read_text() == "repo instructions\n"


@pytest.mark.parametrize("kind", ["foreign", "broken", "chained"])
def test_apply_codex_rejects_unsafe_shared_agents_link(
    tmp_path: Path,
    kind: str,
) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "repo instructions\n")
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    agents = home_dir / ".codex/AGENTS.md"
    agents.parent.mkdir(parents=True)
    external = tmp_path / "external-instructions.md"
    write(external, "external instructions\n")

    if kind == "foreign":
        agents.symlink_to(external)
    elif kind == "broken":
        agents.symlink_to(home_dir / ".claude/CLAUDE.md")
    else:
        shared_target = home_dir / ".claude/CLAUDE.md"
        shared_target.parent.mkdir(parents=True)
        shared_target.symlink_to(external)
        agents.symlink_to(shared_target)

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 1
    assert "Failed to apply config" in result.stderr + result.stdout
    assert external.read_text() == "external instructions\n"
    assert not (home_dir / ".ai-config-backup").exists()


def test_apply_agy_backs_up_contained_plugin_symlinks(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "agy/settings.json", '{"theme":"new"}\n')
    write(home_dir / ".gemini/antigravity-cli/settings.json", '{"theme":"old"}\n')
    plugins = home_dir / ".gemini/antigravity-cli/plugins"
    write(plugins / "node_modules/package/bin.js", "bin\n")
    executable = plugins / "node_modules/.bin/tool"
    executable.parent.mkdir(parents=True)
    executable.symlink_to(Path("../package/bin.js"))
    write(plugins / "src/data/item.txt", "data\n")
    data_link = plugins / "extension/data"
    data_link.parent.mkdir(parents=True)
    data_link.symlink_to(Path("../src/data"), target_is_directory=True)
    repo_plugins = repo_dir / "claude/plugins"
    write(repo_plugins / "node_modules/package/bin.js", "bin\n")
    repo_executable = repo_plugins / "node_modules/.bin/tool"
    repo_executable.parent.mkdir(parents=True)
    repo_executable.symlink_to(Path("../package/bin.js"))
    write(repo_plugins / "src/data/item.txt", "data\n")
    repo_data_link = repo_plugins / "extension/data"
    repo_data_link.parent.mkdir(parents=True)
    repo_data_link.symlink_to(Path("../src/data"), target_is_directory=True)

    result = run_ai_config(repo_dir, home_dir, "apply", "agy")

    assert result.returncode == 0, result.stderr + result.stdout
    assert executable.is_symlink()
    assert data_link.is_symlink()
    snapshots = sorted((home_dir / ".ai-config-backup").iterdir())
    backup_plugins = snapshots[-1] / "agy/plugins"
    assert (backup_plugins / "node_modules/.bin/tool").is_symlink()
    assert (backup_plugins / "extension/data").is_symlink()


@pytest.mark.parametrize("kind", ["relative", "absolute", "chained"])
def test_apply_agy_rejects_plugin_symlink_escape_before_mutation(
    tmp_path: Path,
    kind: str,
) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "agy/settings.json", '{"theme":"new"}\n')
    settings = home_dir / ".gemini/antigravity-cli/settings.json"
    write(settings, '{"theme":"old"}\n')
    plugins = home_dir / ".gemini/antigravity-cli/plugins"
    plugins.mkdir(parents=True)
    write(repo_dir / "claude/plugins/managed.txt", "managed\n")
    outside = home_dir / ".gemini/antigravity-cli/outside.txt"
    write(outside, "outside\n")

    if kind == "relative":
        (plugins / "escape").symlink_to(Path("../outside.txt"))
    elif kind == "absolute":
        (plugins / "escape").symlink_to(outside)
    else:
        (plugins / "inner").symlink_to(Path("../outside.txt"))
        (plugins / "escape").symlink_to(Path("inner"))

    result = run_ai_config(repo_dir, home_dir, "apply", "agy")

    assert result.returncode == 1
    assert "symlink" in (result.stderr + result.stdout).lower()
    assert settings.read_text() == '{"theme":"old"}\n'
    assert outside.read_text() == "outside\n"
    assert not (home_dir / ".ai-config-backup").exists()


def test_apply_agy_rejects_source_plugin_symlink_escape(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "agy/settings.json", '{"theme":"new"}\n')
    outside = tmp_path / "outside-plugin.txt"
    write(outside, "outside\n")
    plugins = repo_dir / "claude/plugins"
    plugins.mkdir(parents=True)
    (plugins / "escape").symlink_to(outside)
    settings = home_dir / ".gemini/antigravity-cli/settings.json"
    write(settings, '{"theme":"old"}\n')

    result = run_ai_config(repo_dir, home_dir, "apply", "agy")

    assert result.returncode == 1
    assert "symlink" in (result.stderr + result.stdout).lower()
    assert settings.read_text() == '{"theme":"old"}\n'
    assert outside.read_text() == "outside\n"
    assert not (home_dir / ".ai-config-backup").exists()


def test_apply_codex_preserves_local_marketplace_paths(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "codex/config.toml", 'model = "shared"\n')
    write(
        home_dir / ".codex/config.toml",
        'model = "local"\n\n'
        "[marketplaces.openai-primary-runtime]\n"
        'source_type = "local"\n'
        "source = 'C:/Users/someone/.cache/codex-runtimes/plugins'\n",
    )

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    config = (home_dir / ".codex/config.toml").read_text()
    # 這是本機路徑:留在這台,但絕不寫進 repo
    assert "[marketplaces.openai-primary-runtime]" in config
    assert "codex-runtimes" in config


def test_init_codex_drops_local_marketplace_paths(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    (repo_dir / "claude").mkdir(exist_ok=True)
    write(
        home_dir / ".codex/config.toml",
        'model = "local"\n\n'
        "[marketplaces.openai-primary-runtime]\n"
        "source = 'C:/Users/someone/.cache/codex-runtimes/plugins'\n",
    )

    result = run_ai_config(repo_dir, home_dir, "init", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    stored = (repo_dir / "codex/config.toml").read_text()
    assert "marketplaces" not in stored
    assert "codex-runtimes" not in stored


_EGM = (
    "[marketplaces.egm]\n"
    'source = "/home/someone/.codex/plugins/cache/egm"\n\n'
    '[plugins."egm@egm"]\nenabled = true\n'
)


def test_init_codex_leaves_out_plugins_from_a_marketplace_only_this_machine_added(
    tmp_path: Path,
) -> None:
    """`codex plugin marketplace add` stays here, so its plugins must too.

    The marketplace block was already machine-local, but the plugin block
    was gathered, so another machine would enable a plugin it never installed.
    """
    repo_dir, home_dir = make_repo(tmp_path)
    (repo_dir / "claude").mkdir(exist_ok=True)
    write(repo_dir / "codex/config.toml", '[plugins."shared@team"]\nenabled = true\n')
    write(
        home_dir / ".codex/config.toml",
        'personality = "x"\n\n'
        '[plugins."shared@team"]\nenabled = true\n\n'
        '[plugins."other@team"]\nenabled = true\n\n'
        '[plugins."github@openai-curated"]\nenabled = true\n\n'
        + _EGM,
    )

    result = run_ai_config(repo_dir, home_dir, "init", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    stored = (repo_dir / "codex/config.toml").read_text()
    assert "egm" not in stored
    # 已經在 repo 裡的 marketplace、OpenAI 的精選目錄照常同步
    assert '[plugins."shared@team"]' in stored
    assert '[plugins."other@team"]' in stored
    assert '[plugins."github@openai-curated"]' in stored


def test_apply_codex_keeps_plugins_from_a_marketplace_only_this_machine_added(
    tmp_path: Path,
) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(
        repo_dir / "codex/config.toml",
        'personality = "shared"\n\n[plugins."shared@team"]\nenabled = true\n',
    )
    write(
        home_dir / ".codex/config.toml",
        'personality = "local"\n\n[plugins."dropped@team"]\nenabled = true\n\n' + _EGM,
    )

    result = run_accepting(partial(run_ai_config, repo_dir, home_dir), "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    config = (home_dir / ".codex/config.toml").read_text()
    assert '[plugins."egm@egm"]' in config
    assert "[marketplaces.egm]" in config
    assert '[plugins."shared@team"]' in config
    # repo 已經同步這個 marketplace 的外掛,所以它不在 repo 裡就照 repo 移除
    assert "dropped@team" not in config


def test_codex_model_choice_stays_on_each_machine() -> None:
    """Which model a machine runs is picked there, often just for one question.

    Claude's model was already machine-local; codex's was synced, so a
    temporary switch on one machine was gathered and then applied to the
    others, and an apply here put back whatever another machine last chose.
    """
    from ai_config.tools.codex import filter_codex_config, merge_codex_config

    shared = (
        'model = "gpt-6-astra"\n'
        'model_reasoning_effort = "medium"\n'
        'personality = "pragmatic"\n\n'
        "[features]\nx = true\n"
    )
    live = (
        'model = "gpt-5.6-luna"\n'
        'model_reasoning_effort = "high"\n'
        'personality = "old"\n\n'
        "[features]\nx = false\n"
    )

    gathered = filter_codex_config(shared, declared=frozenset())
    assert "model =" not in gathered
    assert "model_reasoning_effort" not in gathered
    assert 'personality = "pragmatic"' in gathered

    applied = merge_codex_config(gathered, live)
    assert 'model = "gpt-5.6-luna"' in applied
    assert 'model_reasoning_effort = "high"' in applied
    assert 'personality = "pragmatic"' in applied
    import tomllib
    assert tomllib.loads(applied)["model"] == "gpt-5.6-luna"


def test_codex_hook_trust_stays_on_each_machine() -> None:
    """[hooks.state.*] records which hooks this machine trusts, keyed by its paths.

    Synced, the Windows machine carried a trust entry for
    /home/me/project/... — a path that exists only on the Linux box.
    Like [projects.*], it is kept out of the repo and preserved on apply.
    """
    from ai_config.tools.codex import filter_codex_config, merge_codex_config

    shared = (
        'personality = "pragmatic"\n\n'
        "[hooks.state]\n\n"
        '[hooks.state."/home/me/project/.codex/hooks.json:pre_tool_use:0:0"]\n'
        'trusted_hash = "sha256:linux"\n\n'
        "[features]\nx = true\n"
    )
    live = (
        'personality = "old"\n\n'
        '[hooks.state."remember@remember-dev:hooks/hooks.codex.json:session_start:0:0"]\n'
        'trusted_hash = "sha256:windows"\n'
    )

    gathered = filter_codex_config(shared, declared=frozenset())
    assert "hooks.state" not in gathered
    assert "[features]" in gathered

    applied = merge_codex_config(gathered, live)
    assert "sha256:windows" in applied
    assert "sha256:linux" not in applied
    import tomllib
    assert tomllib.loads(applied)["features"]["x"] is True


def test_apply_drops_hook_trust_for_paths_this_machine_lacks(tmp_path: Path) -> None:
    """Making [hooks.state.*] local protected what earlier syncs had left.

    Windows and the ARM machine kept a trust entry for /home/me/project/... —
    brought over before hook trust stopped syncing, then preserved as
    their own. The file it trusts does not exist there, so it can never
    be used, and codex warned about the settings misplaced under it on
    every start.
    """
    from ai_config.tools.codex import merge_codex_config

    here = tmp_path / "work" / ".codex" / "hooks.json"
    here.parent.mkdir(parents=True)
    here.write_text("{}", encoding="utf-8")
    live = (
        f'[hooks.state."{here.as_posix()}:pre_tool_use:0:0"]\n'
        'trusted_hash = "sha256:here"\n\n'
        '[hooks.state."/nowhere/else/.codex/hooks.json:pre_tool_use:0:0"]\n'
        'trusted_hash = "sha256:gone"\n'
        'model = "gpt-5.5"\n\n'
        '[hooks.state."remember@remember-dev:hooks/hooks.codex.json:session_start:0:0"]\n'
        'trusted_hash = "sha256:plugin"\n'
    )

    applied = merge_codex_config('personality = "pragmatic"\n', live)

    assert "sha256:here" in applied
    assert "sha256:plugin" in applied
    assert "sha256:gone" not in applied
    assert "gpt-5.5" not in applied


def test_apply_strips_settings_misplaced_under_hook_trust() -> None:
    """Only trust belongs there; a model written under it is ignored with a warning."""
    from ai_config.tools.codex import merge_codex_config

    live = (
        '[hooks.state."remember@remember-dev:hooks/hooks.codex.json:session_start:0:0"]\n'
        'trusted_hash = "sha256:plugin"\n'
        'model = "gpt-5.5"\n'
        'model_reasoning_effort = "xhigh"\n'
    )

    applied = merge_codex_config('personality = "pragmatic"\n', live)

    import tomllib
    entry = tomllib.loads(applied)["hooks"]["state"][
        "remember@remember-dev:hooks/hooks.codex.json:session_start:0:0"
    ]
    assert entry == {"trusted_hash": "sha256:plugin"}


def test_codex_ui_state_stays_on_each_machine() -> None:
    """Counters and one-time flags Codex writes read as drift on every status.

    [tui.model_availability_nux] counts how often the new-model notice was
    shown; [notice.model_migrations] records migrations Codex applied; and
    screen_reader_detection_done marks a one-time check. None is a setting,
    and one sits inside [tui] beside status_line, which is.
    """
    import tomllib

    from ai_config.tools.codex import filter_codex_config, merge_codex_config

    shared = (
        'personality = "pragmatic"\n\n'
        "[notice]\nhide_full_access_warning = true\n\n"
        '[notice.model_migrations]\n"a" = "b"\n\n'
        '[tui]\nstatus_line = ["model"]\nscreen_reader_detection_done = true\n\n'
        '[tui.model_availability_nux]\n"gpt-5.5" = 4\n\n'
        "[features]\nx = true\n"
    )
    gathered = filter_codex_config(shared, declared=frozenset())
    assert "model_availability_nux" not in gathered
    assert "model_migrations" not in gathered
    assert "screen_reader_detection_done" not in gathered
    assert "hide_full_access_warning" in gathered
    assert "status_line" in gathered

    live = (
        '[tui]\nstatus_line = ["old"]\nscreen_reader_detection_done = true\n\n'
        '[tui.model_availability_nux]\n"gpt-6" = 2\n\n'
        '[notice.model_migrations]\n"x" = "y"\n'
    )
    applied = tomllib.loads(merge_codex_config(gathered, live))
    assert applied["tui"]["status_line"] == ["model"]
    assert applied["tui"]["screen_reader_detection_done"] is True
    assert applied["tui"]["model_availability_nux"] == {"gpt-6": 2}
    assert applied["notice"]["model_migrations"] == {"x": "y"}
    assert applied["notice"]["hide_full_access_warning"] is True
    assert applied["features"]["x"] is True


def test_codex_windows_table_stays_on_the_machine_that_wrote_it(tmp_path: Path) -> None:
    # Codex 在 Windows 自己寫 [windows] sandbox = "unelevated";apply 刪掉、
    # Codex 寫回,status 每次都多一條差異
    repo_dir, home_dir = make_repo(tmp_path)
    (repo_dir / "claude").mkdir(exist_ok=True)
    write(repo_dir / "codex/config.toml", 'personality = "pragmatic"\n')
    write(
        home_dir / ".codex/config.toml",
        'personality = "pragmatic"\n\n[windows]\nsandbox = "unelevated"\n',
    )

    applied = run_ai_config(repo_dir, home_dir, "apply", "codex")
    assert applied.returncode == 0, applied.stderr + applied.stdout
    assert 'sandbox = "unelevated"' in (home_dir / ".codex/config.toml").read_text()

    status = run_ai_config(repo_dir, home_dir, "status", "codex")
    assert "config.toml" not in status.stdout, status.stdout

    gathered = run_ai_config(repo_dir, home_dir, "init", "codex")
    assert gathered.returncode == 0, gathered.stderr + gathered.stdout
    assert "[windows]" not in (repo_dir / "codex/config.toml").read_text()


def test_codex_desktop_tables_stay_on_the_machine_that_wrote_them(
    tmp_path: Path,
) -> None:
    # Codex Desktop 寫的 node_repl 指向這台的 C:\ 執行檔;進了 data 庫,兩台各寫
    # 各的就在檔尾衝突,套到 Linux 上 Codex 每次啟動都找不到它
    repo_dir, home_dir = make_repo(tmp_path)
    (repo_dir / "claude").mkdir(exist_ok=True)
    # data 庫裡留著另一台推上來的舊副本:apply 不能拿它蓋掉這台的,init 要把它清掉
    write(
        repo_dir / "codex/config.toml",
        'personality = "pragmatic"\n\n'
        '[mcp_servers.rea]\ncommand = "npx"\n\n'
        "[mcp_servers.node_repl]\ncommand = 'C:\\other\\node_repl.exe'\n\n"
        "[mcp_servers.node_repl.env]\n"
        "SKY_CUA_NATIVE_PIPE_DIRECTORY = '\\\\.\\pipe\\codex-stale'\n\n"
        '[desktop]\nfollowUpQueueMode = "steer"\n',
    )
    desktop = (
        "[mcp_servers.node_repl]\n"
        "command = 'C:\\Users\\u\\Codex\\bin\\node_repl.exe'\n\n"
        "[mcp_servers.node_repl.env]\n"
        "SKY_CUA_NATIVE_PIPE_DIRECTORY = '\\\\.\\pipe\\codex-1234'\n\n"
        '[desktop]\nfollowUpQueueMode = "queue"\n'
    )
    write(
        home_dir / ".codex/config.toml",
        'personality = "pragmatic"\n\n'
        '[mcp_servers.rea]\ncommand = "npx"\n\n' + desktop,
    )

    applied = run_ai_config(repo_dir, home_dir, "apply", "codex")
    assert applied.returncode == 0, applied.stderr + applied.stdout
    live = (home_dir / ".codex/config.toml").read_text()
    assert "Codex\\bin\\node_repl.exe" in live
    assert "codex-1234" in live
    assert "codex-stale" not in live
    assert 'followUpQueueMode = "queue"' in live
    assert "steer" not in live

    status = run_ai_config(repo_dir, home_dir, "status", "codex")
    assert status.returncode == 0, status.stderr + status.stdout
    assert "config.toml" not in status.stdout, status.stdout

    gathered = run_ai_config(repo_dir, home_dir, "init", "codex")
    assert gathered.returncode == 0, gathered.stderr + gathered.stdout
    repo = (repo_dir / "codex/config.toml").read_text()
    assert "node_repl" not in repo
    assert "[desktop]" not in repo
    assert "[mcp_servers.rea]" in repo


@pytest.mark.skipif(sys.platform == "win32", reason="Unix symlink")
def test_apply_codex_links_agents_to_claude_md_when_they_match(tmp_path: Path) -> None:
    """A copy goes stale between applies; one machine had the link by hand, another a copy."""
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "repo instructions\n")
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    write(home_dir / ".claude/CLAUDE.md", "repo instructions\n")
    agents = home_dir / ".codex/AGENTS.md"
    write(agents, "stale copy\n")

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    assert agents.is_symlink()
    assert agents.resolve() == (home_dir / ".claude/CLAUDE.md").resolve()
    # 舊的那份在這次 apply 的備份裡
    backups = list((home_dir / ".ai-config-backup").glob("*/codex/AGENTS.md"))
    assert [b.read_text() for b in backups] == ["stale copy\n"]
    again = run_ai_config(repo_dir, home_dir, "apply", "codex")
    assert again.returncode == 0 and "shared with ~/.claude/CLAUDE.md" in again.stdout
    assert agents.is_symlink()
    assert agents.resolve() == (home_dir / ".claude/CLAUDE.md").resolve()


def test_apply_codex_copies_when_claude_md_has_local_edits(tmp_path: Path) -> None:
    """Writing through a link would replace unpushed CLAUDE.md edits the backup lacks."""
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "repo instructions\n")
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    write(home_dir / ".claude/CLAUDE.md", "unpushed local edit\n")

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    agents = home_dir / ".codex/AGENTS.md"
    assert not agents.is_symlink()
    assert agents.read_text() == "repo instructions\n"
    assert (home_dir / ".claude/CLAUDE.md").read_text() == "unpushed local edit\n"
    assert "Apply claude first" in result.stdout


def test_apply_codex_keeps_a_codex_specific_agents_md_separate(tmp_path: Path) -> None:
    repo_dir, home_dir = make_repo(tmp_path)
    write(repo_dir / "claude/CLAUDE.md", "repo instructions\n")
    write(repo_dir / "codex/AGENTS.md", "codex only\n")
    write(repo_dir / "codex/config.toml", 'model = "gpt-5"\n')
    write(home_dir / ".claude/CLAUDE.md", "repo instructions\n")

    result = run_ai_config(repo_dir, home_dir, "apply", "codex")

    assert result.returncode == 0, result.stderr + result.stdout
    agents = home_dir / ".codex/AGENTS.md"
    assert not agents.is_symlink() and agents.read_text() == "codex only\n"


def _codex_apply_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claude: str):
    """In-process Codex settings apply: a staged AGENTS.md and a fake home."""
    from ai_config.tools import codex

    monkeypatch.setattr(codex, "CLAUDE_HOME", tmp_path / ".claude")
    monkeypatch.setattr(codex, "SCRIPT_DIR", tmp_path / "repo")
    monkeypatch.setattr(codex, "codex_agents_shared_target", lambda path=None: None)
    write(tmp_path / ".claude/CLAUDE.md", claude)
    src = tmp_path / "stage"
    write(src / "AGENTS.md", "same\n")
    dst = tmp_path / ".codex"
    write(dst / "AGENTS.md", "old\n")
    return codex, src, dst


def test_a_failed_link_copies_and_says_how(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Windows without Developer Mode cannot make links; apply must still finish."""
    codex, src, dst = _codex_apply_inputs(tmp_path, monkeypatch, "same\n")
    # 別人剛好放在那個位置的檔案不能被拿去當暫存連結刪掉
    write(dst / ".AGENTS.md.acg-link", "someone else's file\n")

    def refuse(*args, **kwargs):
        raise OSError(1314, "A required privilege is not held by the client")

    monkeypatch.setattr(codex.os, "symlink", refuse)

    codex.apply_internal(src, dst, category="settings")

    assert not (dst / "AGENTS.md").is_symlink()
    assert (dst / "AGENTS.md").read_text() == "same\n", "the fallback copy happened"
    assert (dst / ".AGENTS.md.acg-link").read_text() == "someone else's file\n"
    assert not list(dst.glob(".AGENTS.md.acg-link-*"))
    out = capsys.readouterr().out
    assert "copied instead" in out and ("New-Item" in out or "ln -sf" in out)


def test_an_unreadable_claude_md_keeps_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex, src, dst = _codex_apply_inputs(tmp_path, monkeypatch, "same\n")
    real = Path.read_bytes

    def unreadable(self: Path) -> bytes:
        if self.name == "CLAUDE.md":
            raise PermissionError("denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", unreadable)

    codex.apply_internal(src, dst, category="settings")

    assert not (dst / "AGENTS.md").is_symlink()
    assert (dst / "AGENTS.md").read_text() == "same\n"


@pytest.mark.skipif(sys.platform == "win32", reason="Unix symlink")
def test_a_linked_claude_home_is_not_linked_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link through a linked ~/.claude can point outside the managed root."""
    from ai_config.tools import codex

    elsewhere = tmp_path / "elsewhere"
    write(elsewhere / "CLAUDE.md", "same\n")
    (tmp_path / ".claude").symlink_to(elsewhere, target_is_directory=True)
    monkeypatch.setattr(codex, "CLAUDE_HOME", tmp_path / ".claude")
    staged = tmp_path / "stage/AGENTS.md"
    write(staged, "same\n")

    assert codex._link_to_claude_md(staged, tmp_path / ".codex/AGENTS.md") is False


def test_a_replayed_link_to_a_file_is_a_file_link(tmp_path: Path) -> None:
    """Windows reads a file link made with directory semantics as a broken folder."""
    from ai_config import applyplan

    target = tmp_path / "CLAUDE.md"
    write(target, "shared\n")
    link = tmp_path / "AGENTS.md"
    try:
        applyplan._link(link, {"kind": "symlink", "target": str(target)})
    except OSError:
        pytest.skip("this machine cannot create symlinks")

    assert link.is_symlink() and link.is_file()
    assert link.read_text() == "shared\n"
