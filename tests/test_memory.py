"""Shared memory: one notebook in the data repo that every tool reads."""

import subprocess
from pathlib import Path

import pytest
from push_helpers import patch_push
from test_apply_projection import run_ai_config, write
from test_commands import make_full_repo

from ai_config import memory_journal, memory_paths, push_preflight
from ai_config.safety import is_reparse_point


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:owner/repo.git", "owner--repo"),
        ("https://github.com/owner/repo", "owner--repo"),
        ("ssh://git@code-host/team/sample.git", "team--sample"),
        ("/srv/git/team/tool.git", "team--tool"),
        ("https://host/own er/re po.git", "own-er--re-po"),
        ("nonsense", ""),
        ("", ""),
    ],
)
def test_parse_project_key(url: str, expected: str) -> None:
    assert memory_paths.parse_project_key(url) == expected


def test_block_install_is_idempotent_and_reversible() -> None:
    original = "# My rules\n\nKeep it short.\n"
    once = memory_paths.with_block(original)
    assert once.count(memory_paths.BLOCK_BEGIN) == 1
    assert memory_paths.with_block(once) == once
    assert memory_paths.without_block(once) == original
    assert memory_paths.without_block(memory_paths.with_block("")) == ""


def test_project_key_falls_back_to_directory_name(tmp_path: Path) -> None:
    plain = tmp_path / "loose dir"
    plain.mkdir()
    key = memory_paths.project_key(plain)
    assert key.key == "loose-dir"
    assert key.stable is False


def _repo(path: Path, origin: "str | None" = None) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    if origin is not None:
        subprocess.run(
            ["git", "-C", str(path), "remote", "add", "origin", origin],
            check=True, capture_output=True,
        )
    return path


@pytest.mark.parametrize(
    ("url", "remote"),
    [
        ("https://github.com/owner/repo.git", "owner--repo"),
        ("git@github.com:owner/repo.git", "owner--repo"),
    ],
)
def test_a_host_remote_keys_the_project_as_before(tmp_path: Path, url: str, remote: str) -> None:
    key = memory_paths.project_key(_repo(tmp_path / "work", url))
    assert (key.key, key.stable, key.source) == (remote, True, "remote")


@pytest.mark.parametrize("form", ["path", "file-url"])
def test_a_local_path_origin_follows_to_its_host_remote(tmp_path: Path, form: str) -> None:
    """2026-12-19: a clone of /home/<user>/ai-config was keyed <user>--ai-config."""
    upstream = _repo(tmp_path / "home" / "someone" / "ai-config", "https://github.com/owner/ai-config.git")
    origin = str(upstream) if form == "path" else upstream.resolve().as_uri()
    clone = _repo(tmp_path / "work" / "ai-config", origin)

    key = memory_paths.project_key(clone)

    assert (key.key, key.stable, key.source) == ("owner--ai-config", True, "remote")


def test_a_local_path_origin_without_a_remote_is_not_stable(tmp_path: Path) -> None:
    upstream = _repo(tmp_path / "home" / "someone" / "tool")
    clone = _repo(tmp_path / "work" / "my tool", str(upstream))

    key = memory_paths.project_key(clone)

    assert (key.key, key.stable, key.source) == ("my-tool", False, "local-remote")


def test_a_local_path_origin_is_followed_only_one_hop(tmp_path: Path) -> None:
    first = _repo(tmp_path / "first", "https://github.com/owner/tool.git")
    second = _repo(tmp_path / "second", str(first))
    clone = _repo(tmp_path / "clone", str(second))

    key = memory_paths.project_key(clone)

    assert (key.stable, key.source) == (False, "local-remote")
    assert key.key == "clone"


def test_a_local_path_origin_that_is_gone_is_not_stable(tmp_path: Path) -> None:
    clone = _repo(tmp_path / "clone", str(tmp_path / "removed" / "tool"))

    key = memory_paths.project_key(clone)

    assert (key.key, key.stable, key.source) == ("clone", False, "local-remote")


def test_a_home_relative_origin_is_a_local_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _repo(tmp_path / "src" / "tool", "https://github.com/owner/tool.git")
    clone = _repo(tmp_path / "work" / "tool", "~/src/tool")

    key = memory_paths.project_key(clone)

    assert (key.key, key.stable) == ("owner--tool", True)


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("/srv/git/team/tool.git", True),
        ("~/src/tool", True),
        ("file:///srv/git/tool.git", True),
        ("C:\\Users\\me\\tool", True),
        ("D:/work/tool", True),
        ("https://github.com/owner/repo.git", False),
        ("git@github.com:owner/repo.git", False),
        ("ssh://git@code-host/team/sample.git", False),
    ],
)
def test_which_origins_are_local_paths(url: str, local: bool) -> None:
    assert (memory_paths.local_remote_path(url) is not None) is local


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_enable_links_and_installs_rules_then_disable_restores(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)
    live_rules = home_dir / ".claude" / "CLAUDE.md"
    (home_dir / ".gemini").mkdir()
    write(live_rules, "# live rules\n")

    result = run_ai_config(repo_dir, home_dir, "memory", "enable")
    assert result.returncode == 0, result.stdout + result.stderr

    link = home_dir / ".claude" / "shared-memory"
    assert is_reparse_point(link)
    assert link.resolve() == (repo_dir / "memory").resolve()
    assert (repo_dir / "memory" / "MEMORY.md").is_file()
    assert live_rules.read_text(encoding="utf-8").startswith("# live rules\n")
    assert memory_paths.BLOCK_BEGIN in live_rules.read_text(encoding="utf-8")
    source_rules = repo_dir / "claude" / "CLAUDE.md"
    assert memory_paths.BLOCK_BEGIN in source_rules.read_text(encoding="utf-8")
    agy_rules = home_dir / ".gemini/config/rules/acg-global.md"
    assert "trigger: always_on" in agy_rules.read_text(encoding="utf-8")
    assert "~/.claude/CLAUDE.md" in agy_rules.read_text(encoding="utf-8")

    # 第二次啟用不能疊出第二個區塊
    again = run_ai_config(repo_dir, home_dir, "memory", "enable")
    assert again.returncode == 0
    assert live_rules.read_text(encoding="utf-8").count(memory_paths.BLOCK_BEGIN) == 1

    status = run_ai_config(repo_dir, home_dir, "memory", "status")
    assert status.returncode == 0
    assert "已安裝" in status.stdout
    assert "指向記憶目錄" in status.stdout
    # 保留天數各機器自己設,status 要說這台用的是多少
    assert "這台機器的交接整理:結案滿 1 小時封存" in status.stdout
    assert "封存區保留 120 天" in status.stdout

    disabled = run_ai_config(repo_dir, home_dir, "memory", "disable")
    assert disabled.returncode == 0, disabled.stdout + disabled.stderr
    assert not link.exists() and not is_reparse_point(link)
    assert live_rules.read_text(encoding="utf-8") == "# live rules\n"
    assert source_rules.read_text(encoding="utf-8") == "repo instructions\n"
    assert agy_rules.is_file()
    assert "agy 規則未安裝" in run_ai_config(repo_dir, home_dir, "memory", "status").stdout
    # 停用保留筆記
    assert (repo_dir / "memory" / "MEMORY.md").is_file()


def test_enable_refuses_when_link_path_is_a_real_directory(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)
    (home_dir / ".claude" / "shared-memory").mkdir(parents=True)
    result = run_ai_config(repo_dir, home_dir, "memory", "enable")
    assert result.returncode == 1
    assert "無法建立連結" in result.stderr


def test_status_never_writes(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)
    result = run_ai_config(repo_dir, home_dir, "memory", "status")
    assert result.returncode == 0
    assert not (repo_dir / "memory").exists()
    assert not (home_dir / ".claude" / "shared-memory").exists()


def test_push_scopes_treat_memory_as_its_own_range() -> None:
    assert push_preflight._push_scopes("memory") == ["memory"]
    assert push_preflight._push_scopes("claude") == ["claude"]
    assert push_preflight._push_scopes("all")[-1] == "memory"
    assert "memory" not in push_preflight._push_scopes("codex")


def test_only_memory_changes_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_push(monkeypatch, "_working_paths", lambda: ["memory/MEMORY.md"])
    assert push_preflight._only_memory_changes() is True
    patch_push(monkeypatch, "_working_paths", lambda: ["memory/x.md", "claude/CLAUDE.md"]
    )
    assert push_preflight._only_memory_changes() is False
    patch_push(monkeypatch, "_working_paths", list)
    assert push_preflight._only_memory_changes() is False


def test_pull_merges_unsaved_memory_the_remote_also_changed(tmp_path: Path) -> None:
    """It used to refuse here and the advice led nowhere (2026-10-21, again 2026-12-10/11)."""
    from data_repo_helpers import (
        configure_git_identity,
        create_data_remote,
        run_data_cli,
        run_git,
    )

    remote, data_repo = create_data_remote(tmp_path)
    # 遠端與本機都改了同一份記憶,fast-forward 才會被 git 拒絕
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", str(remote), str(other)], check=True, capture_output=True
    )
    configure_git_identity(other)
    write(other / "memory" / "MEMORY.md", "# notes\n- from the other machine\n")
    run_git(other, "add", ".")
    run_git(other, "commit", "-m", "remote memory")
    run_git(other, "push", "origin", "HEAD")
    write(data_repo / "memory" / "MEMORY.md", "# notes\n")
    run_git(data_repo, "add", ".")
    run_git(data_repo, "commit", "-m", "local base")
    # 讓本機先落後一個提交,再改同一份檔案而不提交
    run_git(data_repo, "reset", "-q", "--hard", "HEAD~1")
    run_git(data_repo, "fetch", "-q")
    write(data_repo / "memory" / "MEMORY.md", "# notes\n- remembered here\n")
    home = tmp_path / "home2"
    home.mkdir()

    result = run_data_cli(data_repo, home, "pull")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "已自動合併" in result.stdout
    merged = (data_repo / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    assert "- remembered here" in merged and "- from the other machine" in merged
    assert run_git(data_repo, "rev-list", "--count", "HEAD..@{upstream}") == "0"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/home/user/project", "-home-user-project"),
        ("/home/user/project/", "-home-user-project"),
        ("/tmp/中文 dir", "-tmp----dir"),
        ("/srv/a.b_c", "-srv-a-b-c"),
    ],
)
def test_session_slug_matches_claude_projects_naming(path: str, expected: str) -> None:
    assert memory_paths.session_slug(Path(path)) == expected


def _run_in_project(repo_dir: Path, home_dir: Path, project: Path, *args: str):
    import os
    import subprocess
    import sys

    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["AI_CONFIG_REPO"] = str(repo_dir)
    # CI 沒有安裝套件,子行程要靠 PYTHONPATH 才找得到 ai_config
    env["PYTHONPATH"] = str(repo_dir)
    return subprocess.run(
        [sys.executable, "-m", "ai_config", *args],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_adopt_moves_journal_into_project_memory_and_release_undoes(
    tmp_path: Path,
) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)
    # 隔離 HOME 裡假裝裝了 remember plugin
    (home_dir / ".claude/plugins/cache/claude-plugins-official/remember/0.25.0").mkdir(
        parents=True
    )
    write(home_dir / ".remember/config.json", '{"model": "sonnet"}\n')

    project = tmp_path / "proj"
    project.mkdir()
    assert _git(project, "init", "-q").returncode == 0
    assert (
        _git(project, "remote", "add", "origin", "git@github.com:o/r.git").returncode
        == 0
    )
    write(project / ".remember/recent.md", "# Recent\n- did things\n")
    write(project / ".remember/.gitignore", "*\n")
    write(project / ".remember/logs/x.log", "noise\n")

    result = _run_in_project(repo_dir, home_dir, project, "memory", "adopt")
    assert result.returncode == 0, result.stdout + result.stderr

    target = repo_dir / "memory/projects/o--r/journal"
    assert (home_dir / ".claude/shared-memory").resolve() == repo_dir / "memory"
    assert (target / "recent.md").read_text(
        encoding="utf-8"
    ) == "# Recent\n- did things\n"
    assert (target / "logs/x.log").is_file()
    assert "logs/" in (target / ".gitignore").read_text(encoding="utf-8")
    assert not (target / "logs" / ".gitignore").exists()
    link = repo_dir / "memory/journal" / memory_paths.session_slug(project)
    assert is_reparse_point(link) and link.resolve() == target.resolve()
    # 專案內的 .remember 變成指向共用日誌的連結,打開就看得到同一份資料
    entry = project / ".remember"
    assert is_reparse_point(entry) and entry.resolve() == target.resolve()
    assert (entry / "recent.md").read_text(
        encoding="utf-8"
    ) == "# Recent\n- did things\n"
    exclude = _git(project, "rev-parse", "--git-path", "info/exclude").stdout.strip()
    assert ".remember" in (project / exclude).read_text(encoding="utf-8").splitlines()
    assert _git(project, "status", "--short").stdout.strip() == ""
    assert "journal/" in (repo_dir / "memory/.gitignore").read_text(encoding="utf-8")
    # 使用者全域設定:加了 data_dir,原本的鍵保留
    config = (home_dir / ".remember/config.json").read_text(encoding="utf-8")
    assert memory_journal.JOURNAL_TEMPLATE in config and '"model": "sonnet"' in config

    again = _run_in_project(repo_dir, home_dir, project, "memory", "adopt")
    assert again.returncode == 0 and "已經在共用記憶裡" in again.stdout

    released = _run_in_project(repo_dir, home_dir, project, "memory", "release")
    assert released.returncode == 0, released.stdout + released.stderr
    assert not is_reparse_point(link) and link.is_dir()
    assert (link / "recent.md").is_file()
    assert not (target / "recent.md").exists()
    # release 之後 .remember 改指本機那份
    assert is_reparse_point(entry) and entry.resolve() == link.resolve()
    assert (entry / "recent.md").is_file()


def test_readopt_repairs_a_migrated_remember_folder(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)
    (home_dir / ".claude/plugins/cache/claude-plugins-official/remember/0.25.0").mkdir(
        parents=True
    )
    project = tmp_path / "proj"
    project.mkdir()
    assert _git(project, "init", "-q").returncode == 0
    assert (
        _git(project, "remote", "add", "origin", "git@github.com:o/r.git").returncode
        == 0
    )
    write(project / ".remember/recent.md", "# Recent\n")
    assert (
        _run_in_project(repo_dir, home_dir, project, "memory", "adopt").returncode == 0
    )

    # 模擬舊版留下的狀態:搬完只剩通知與 .gitignore 的普通目錄
    entry = project / ".remember"
    entry.unlink()
    entry.mkdir()
    write(entry / "MIGRATED-TO.txt", "Memory data migrated to:\n  somewhere\n")
    write(entry / ".gitignore", "*\n")

    again = _run_in_project(repo_dir, home_dir, project, "memory", "adopt")
    assert again.returncode == 0, again.stdout + again.stderr
    assert ".remember ->" in again.stdout
    target = repo_dir / "memory/projects/o--r/journal"
    assert is_reparse_point(entry) and entry.resolve() == target.resolve()

    third = _run_in_project(repo_dir, home_dir, project, "memory", "adopt")
    assert "已經在共用記憶裡" in third.stdout
    # 沒事可做就不建備份
    assert "已備份到" not in third.stdout


def test_foreign_remember_link_is_left_alone(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)
    (home_dir / ".claude/plugins/cache/claude-plugins-official/remember/0.25.0").mkdir(
        parents=True
    )
    project = tmp_path / "proj"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (project / ".remember").symlink_to(elsewhere)

    result = _run_in_project(repo_dir, home_dir, project, "memory", "adopt")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "指向別處" in result.stdout
    assert (project / ".remember").resolve() == elsewhere.resolve()


def test_adopt_refuses_to_override_a_custom_data_dir(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)
    (home_dir / ".claude/plugins/cache/claude-plugins-official/remember/0.25.0").mkdir(
        parents=True
    )
    write(home_dir / ".remember/config.json", '{"data_dir": "~/elsewhere/{slug}"}\n')
    project = tmp_path / "proj"
    project.mkdir()
    result = _run_in_project(repo_dir, home_dir, project, "memory", "adopt")
    assert result.returncode == 1
    assert "elsewhere" in result.stderr
    assert '"data_dir": "~/elsewhere/{slug}"' in (
        home_dir / ".remember/config.json"
    ).read_text(encoding="utf-8")


def test_disable_removes_only_our_journal_setting(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)
    (home_dir / ".claude/plugins/cache/claude-plugins-official/remember/0.25.0").mkdir(
        parents=True
    )
    assert run_ai_config(repo_dir, home_dir, "memory", "enable").returncode == 0
    config_path = home_dir / ".remember/config.json"
    assert memory_journal.JOURNAL_TEMPLATE in config_path.read_text(encoding="utf-8")
    assert run_ai_config(repo_dir, home_dir, "memory", "disable").returncode == 0
    assert not config_path.exists()


def test_rules_block_is_identical_on_every_machine() -> None:
    # 區塊會寫進同步的 CLAUDE.md;嵌入本機的執行檔名稱會讓每台機器互相改寫
    assert "acg memory path" in memory_paths.RULES_BLOCK
    assert "ai-config.sh" not in memory_paths.RULES_BLOCK
    assert "{" not in memory_paths.RULES_BLOCK


def test_home_remember_config_dir_is_not_a_legacy_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".remember").mkdir(parents=True)
    (home / ".remember" / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(memory_paths, "HOME", home)
    assert memory_journal.legacy_journal_dir(home) is None
    assert memory_journal.journal_state(home)[0] == "none"
    project = tmp_path / "proj"
    (project / ".remember").mkdir(parents=True)
    assert memory_journal.legacy_journal_dir(project) == project / ".remember"


def test_the_rules_let_a_tools_own_auto_memory_be() -> None:
    """Claude Code's auto memory instructions always won over "don't write auto memory".

    A prompt audit found six notes written after that rule shipped; the
    rule now splits the two instead of forbidding one.
    """
    assert "不寫進工具" not in memory_paths.RULES_BLOCK
    assert "auto memory" in memory_paths.RULES_BLOCK


def test_the_rules_say_when_a_handoff_is_written() -> None:
    """A session wrote a handoff at 17% context because it asked another session for help.

    Asking for a part of the work is a message, not a handoff; both the
    rules block and the handoff skill say so.
    """
    repo = Path(__file__).resolve().parents[1]
    skill = (repo / "plugin" / "skills" / "handoff" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for text in (memory_paths.RULES_BLOCK, skill):
        assert "/clear" in text
        assert "acg msg" in text
