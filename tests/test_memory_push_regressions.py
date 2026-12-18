"""Exercise memory push boundaries using disposable Git repositories."""

import subprocess
from pathlib import Path

import pytest
from push_helpers import patch_push

from ai_config import autopush, push_preflight, push_publish
from ai_config.commands import push, sync


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def data_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "--initial-branch=main")
    repo = tmp_path / "data"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    git(repo, "config", "user.name", "Test User")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "claude").mkdir()
    (repo / "claude/settings.json").write_text("{}\n", encoding="utf-8")
    git(repo, "add", "claude")
    git(repo, "commit", "-m", "Initial configuration")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "--set-upstream", "origin", "main")
    patch_push(monkeypatch, "SCRIPT_DIR", repo)
    monkeypatch.setattr(sync, "SCRIPT_DIR", repo)
    patch_push(monkeypatch, "configured_remote_provider", lambda: "git")
    patch_push(monkeypatch, "_remote_is_read_only", lambda: False)
    patch_push(monkeypatch, "_ALLOW_SECRET_PATHS", False)
    monkeypatch.setattr(autopush, "SCRIPT_DIR", repo)
    return repo


def tracked_memory(repo: Path) -> Path:
    root = repo / "memory"
    root.mkdir()
    (root / "MEMORY.md").write_text("# Notes\n", encoding="utf-8")
    git(repo, "add", "memory")
    git(repo, "commit", "-m", "Add notes")
    git(repo, "push")
    return root


def test_push_all_without_optional_directories_can_review_and_cancel(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = data_repo / "claude/settings.json"
    settings.write_text('{"theme": "dark"}\n', encoding="utf-8")
    reviewed = []

    def decline(prompt: str) -> bool:
        reviewed.append(git(data_repo, "diff", "--cached", "--name-only"))
        return False

    patch_push(monkeypatch, "confirm_prompt", decline)
    # 沒拿到確認就沒推,離開碼要讓呼叫端分得出來
    assert push.do_push("all") == 1
    assert reviewed == ["claude/settings.json"]
    assert git(data_repo, "diff", "--cached", "--name-only") == ""
    assert git(data_repo, "diff", "--name-only") == "claude/settings.json"
    assert not (data_repo / "memory").exists()


def test_nothing_to_push_is_a_no_op_not_a_failure(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """暫存後沒有實質差異(例如純換行變動)是 no-op,不是失敗。"""
    settings = data_repo / "claude/settings.json"
    settings.write_text('{"theme": "dark"}\n', encoding="utf-8")
    # git status 看得到修改,但暫存差異是空的
    patch_push(monkeypatch, "_staged_diff", lambda: "")

    assert push.do_push("claude") == 0


@pytest.mark.parametrize("scope", ["memory", "all"])
def test_missing_memory_root_refuses_push_before_staging(
    data_repo: Path, scope: str, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").unlink()
    root.rmdir()

    assert push.do_push(scope) == 1
    assert "Memory directory is missing" in capsys.readouterr().err
    assert git(data_repo, "diff", "--cached", "--name-only") == ""
    assert git(data_repo, "diff", "--name-only") == "memory/MEMORY.md"


def test_memory_root_disappearing_after_preflight_refuses_staging(
    data_repo: Path,
) -> None:
    root = tracked_memory(data_repo)
    assert push_preflight._push_preflight(["memory"]) is not None
    (root / "MEMORY.md").unlink()
    root.rmdir()

    assert push_publish._stage_push_changes(["memory"]) is None
    assert git(data_repo, "diff", "--cached", "--name-only") == ""


def test_individual_memory_deletion_allowed_while_root_exists(
    data_repo: Path,
) -> None:
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").unlink()

    reviewed = push_publish._stage_push_changes(["memory"])
    assert reviewed is not None
    assert "deleted file" in reviewed
    assert push_publish._staged_push_matches(["memory"], reviewed)

    # An empty root can vanish without changing the Git diff after review.
    root.rmdir()
    assert not push_publish._staged_push_matches(["memory"], reviewed)
    assert push_publish._unstage_tools(push_preflight._push_scopes("all"))
    assert git(data_repo, "diff", "--cached", "--name-only") == ""


@pytest.mark.parametrize(
    ("relative", "content", "message"),
    [
        ("memory/auth.json", "{}\n", "Credential files"),
        ("memory/MEMORY.md", "password = s3cretValue\n", "Potential credential"),
        ("notes.md", "outside\n", "Unexpected repository changes"),
    ],
)
def test_optional_scope_filter_keeps_staged_safety_checks(
    data_repo: Path,
    relative: str,
    content: str,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").write_text("# Changed notes\n", encoding="utf-8")
    (data_repo / relative).write_text(content, encoding="utf-8")

    assert push_publish._stage_push_changes(push_preflight._push_scopes("all")) is None
    assert message in capsys.readouterr().err
    assert git(data_repo, "diff", "--cached", "--name-only") == ""


def test_memory_push_preserves_other_pre_staged_changes(
    data_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").write_text("# Changed notes\n", encoding="utf-8")
    (data_repo / "claude/settings.json").write_text(
        '{"theme": "dark"}\n', encoding="utf-8"
    )
    git(data_repo, "add", "claude")

    assert push.do_push("memory") == 1
    assert "pre-staged changes" in capsys.readouterr().err
    assert git(data_repo, "diff", "--cached", "--name-only") == "claude/settings.json"


def test_memory_push_refuses_unpublished_configuration_commits(
    data_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tracked_memory(data_repo)
    (data_repo / "claude/settings.json").write_text(
        '{"theme": "dark"}\n', encoding="utf-8"
    )
    git(data_repo, "add", "claude")
    git(data_repo, "commit", "-m", "Unpublished configuration")

    assert push.do_push("memory") == 1
    assert "outside the selected tools" in capsys.readouterr().err
    assert git(data_repo, "rev-list", "--count", "@{upstream}..HEAD") == "1"


def test_a_config_change_does_not_cancel_the_scheduled_memory_push(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nightly run pushes memory only; other directories are not its business.

    A settings edit left uncommitted once cancelled the whole scheduled run,
    with nobody watching, and the advice printed was to run the very command
    that had just failed.
    """
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").write_text("# Notes\n\nnew line\n", encoding="utf-8")
    (data_repo / "claude/settings.json").write_text('{"theme": "dark"}\n', encoding="utf-8")
    staged = []

    def accept(prompt: str) -> bool:
        staged.append(git(data_repo, "diff", "--cached", "--name-only"))
        return True

    patch_push(monkeypatch, "confirm_prompt", accept)

    assert push.do_push("memory") == 0
    # 只收記憶,設定的改動原封不動留在工作區
    assert staged == ["memory/MEMORY.md"]
    assert git(data_repo, "diff", "--name-only") == "claude/settings.json"


def test_another_tools_change_still_cancels_a_hand_picked_scope(
    data_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Choosing one tool by hand is different: a missed directory is worth saying."""
    tracked_memory(data_repo)
    (data_repo / "claude/settings.json").write_text('{"theme": "dark"}\n', encoding="utf-8")
    (data_repo / "codex").mkdir()
    (data_repo / "codex/config.toml").write_text("x = 1\n", encoding="utf-8")

    assert push.do_push("claude") == 1
    assert "outside the selected tools" in capsys.readouterr().err


SECRET_NOTE = "memory/projects/o--r/journal/today-2026-10-19.done.md"


def _token_line() -> str:
    # 在執行時才組出來:原始碼裡的假憑證字面值會被 gitleaks 擋下
    return "UPDATE_TOKEN=" + "abc123def456" + "\n"


def _untracked(repo: Path) -> list[str]:
    """Changes left after a push, less the reviewed-line list a waiver leaves for the next push."""
    return [
        line[3:] for line in git(repo, "status", "--porcelain", "--untracked-files=all").splitlines()
        if line[3:] != "memory/.secret-reviewed"
    ]


def _write_secret_note(repo: Path, text: str) -> Path:
    secret = repo / SECRET_NOTE
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text(text, encoding="utf-8")
    return secret


def _record_review(monkeypatch: pytest.MonkeyPatch, repo: Path) -> "list[str]":
    """Accept the push and keep what was staged when the question was asked."""
    shown: list[str] = []

    def accept(prompt: str) -> bool:
        shown.append(git(repo, "diff", "--cached", "--name-only"))
        return True

    patch_push(monkeypatch, "confirm_prompt", accept)
    return shown


def test_a_memory_push_leaves_out_a_note_with_a_token_and_sends_the_rest(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A Windows machine: one journal line with a token kept the whole notebook local."""
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").write_text("# Notes\n\na new handoff pointer\n", encoding="utf-8")
    secret = _write_secret_note(data_repo, "## 10:00\n.env 缺 " + _token_line())
    shown = _record_review(monkeypatch, data_repo)

    assert push.do_push("memory") == 0

    out = capsys.readouterr()
    assert SECRET_NOTE in out.out + out.err
    assert shown == ["memory/MEMORY.md"], "確認時看到的清單裡就沒有它"
    assert git(data_repo, "rev-list", "--count", "@{upstream}..HEAD") == "0"
    assert "a new handoff pointer" in git(data_repo, "show", "origin/main:memory/MEMORY.md")
    assert git(data_repo, "ls-files", "--others", "--exclude-standard") == SECRET_NOTE
    assert autopush.held_notes() == [SECRET_NOTE]

    # 值拿掉之後下一次上傳就帶上它,也不再算留下的
    secret.write_text("## 10:00\n.env 缺 UPDATE_TOKEN(值已移除)\n", encoding="utf-8")
    assert push.do_push("memory") == 0
    assert SECRET_NOTE in git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")
    assert autopush.held_notes() == []


def test_only_a_note_with_a_token_changed_leaves_nothing_to_push(
    data_repo: Path,
) -> None:
    tracked_memory(data_repo)
    _write_secret_note(data_repo, _token_line())
    head = git(data_repo, "rev-parse", "HEAD")

    assert push.do_push("memory") == 0
    assert git(data_repo, "rev-parse", "HEAD") == head
    assert autopush.held_notes() == [SECRET_NOTE]


def test_a_push_that_names_a_tool_still_stops_on_a_token(
    data_repo: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A tool's settings go together, so leaving one file out could break the rest."""
    tracked_memory(data_repo)
    _write_secret_note(data_repo, _token_line())
    (data_repo / "claude/settings.json").write_text('{"theme": "dark"}\n', encoding="utf-8")
    held: set[str] = set()

    assert push_publish._stage_push_changes(push_preflight._push_scopes("all"), held) is None
    assert "push cancelled" in capsys.readouterr().err
    assert held == set()


def test_an_index_with_a_token_stops_the_whole_push(
    data_repo: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Pushing notes without the index that links them would hide them from other machines."""
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").write_text("# Notes\n" + _token_line(), encoding="utf-8")
    (root / "topics").mkdir()
    (root / "topics/new.md").write_text("a new note\n", encoding="utf-8")

    assert push.do_push("memory") == 1
    assert "push cancelled" in capsys.readouterr().err
    assert git(data_repo, "diff", "--cached", "--name-only") == ""


@pytest.mark.parametrize("target", ["memory/topics/archive/deploy.md", "memory/topics/renamed.md"])
def test_a_moved_note_with_a_token_keeps_its_old_copy_on_the_remote(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, target: str,
) -> None:
    """Holding back only the new name would push the deletion of the old one."""
    root = tracked_memory(data_repo)
    (root / "topics").mkdir()
    body = "deploy notes, with enough lines to look like the same file\n" * 8
    (root / "topics/deploy.md").write_text(body, encoding="utf-8")
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "note")
    git(data_repo, "push")
    moved = data_repo / target
    moved.parent.mkdir(parents=True, exist_ok=True)
    (root / "topics/deploy.md").rename(moved)
    moved.write_text(body + _token_line(), encoding="utf-8")
    (root / "MEMORY.md").write_text("# Notes\n- updated\n", encoding="utf-8")
    shown = _record_review(monkeypatch, data_repo)

    assert push.do_push("memory") == 0
    assert shown == ["memory/MEMORY.md"]
    assert "memory/topics/deploy.md" in git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")


def test_the_review_does_not_list_a_left_out_note(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").write_text("# Notes\n- updated\n", encoding="utf-8")
    _write_secret_note(data_repo, _token_line())
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: False)

    push.do_push("memory")

    review = capsys.readouterr().out.split("Configuration changes to commit:", 1)[1]
    review = review.split("These notes look like", 1)[0]
    assert "today-2026-10-19" not in review.split("diff --git", 1)[0]


def test_the_review_lists_what_is_staged_with_names_unquoted(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """git status quotes a non-ASCII name; the review reads the index with -z instead."""
    root = tracked_memory(data_repo)
    (root / "topics").mkdir()
    (root / "topics/部署.md").write_text("a note\n", encoding="utf-8")
    _write_secret_note(data_repo, _token_line())
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: False)

    push.do_push("memory")

    review = capsys.readouterr().out.split("Configuration changes to commit:", 1)[1]
    listed = review.split("diff --git", 1)[0]
    assert "A  memory/topics/部署.md" in listed
    assert "today-2026-10-19" not in listed.split("These notes look like", 1)[0]


def test_a_control_character_in_a_name_cannot_forge_the_review() -> None:
    shown = push_preflight._shown_path("memory/a\nM  memory/innocent.md\x1b[2K")

    assert "\n" not in shown and "\x1b" not in shown
    assert push_preflight._shown_path("memory/topics/部署.md") == "memory/topics/部署.md"


def test_a_held_note_does_not_block_a_tool_push(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """2026-10-27: push codex said to push memory first, and memory push kept the note.

    The note is left out by memory push on purpose, so a push that does not
    select memory has nothing to wait for. Any other memory change still stops it.
    """
    tracked_memory(data_repo)
    _write_secret_note(data_repo, _token_line())
    (data_repo / "claude/settings.json").write_text('{"theme": "dark"}\n', encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("claude") == 0

    assert "claude/settings.json" in git(data_repo, "show", "--name-only", "--format=", "origin/main")
    assert git(data_repo, "ls-files", "--others", "--exclude-standard") == SECRET_NOTE
    assert "疑似含憑證的筆記留在本機" in capsys.readouterr().out


def test_a_memory_change_waits_for_memory_push_instead_of_blocking_a_tool_push(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Memory is always changing; blocking push claude on it stranded agents (2026-11-13).

    Before 1.0.160 this refused the tool push until memory was pushed first.
    The memory change now stays in the worktree for memory push to handle.
    """
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").write_text("# Notes\n- unpushed\n", encoding="utf-8")
    (data_repo / "claude/settings.json").write_text('{"theme": "dark"}\n', encoding="utf-8")
    staged = []

    def accept(prompt: str) -> bool:
        staged.append(git(data_repo, "diff", "--cached", "--name-only"))
        return True

    patch_push(monkeypatch, "confirm_prompt", accept)

    assert push.do_push("claude") == 0
    assert staged == ["claude/settings.json"]
    assert git(data_repo, "diff", "--name-only") == "memory/MEMORY.md"


def test_an_index_with_a_token_stays_behind_while_the_tool_push_goes(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A credential in the index stops a memory push; it must not ride along with claude."""
    root = tracked_memory(data_repo)
    (root / "MEMORY.md").write_text("# Notes\n" + _token_line(), encoding="utf-8")
    (data_repo / "claude/settings.json").write_text('{"theme": "dark"}\n', encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("claude") == 0
    assert "memory/MEMORY.md" not in git(data_repo, "show", "--name-only", "--format=", "HEAD")


def test_an_archived_note_with_a_token_does_not_block_a_tool_push(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing a handoff moves it into archive/; memory push leaves out the move as a whole."""
    root = tracked_memory(data_repo)
    (root / "handoff").mkdir()
    (root / "handoff/line.md").write_text("an open line\n", encoding="utf-8")
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "handoff")
    git(data_repo, "push")
    (root / "handoff/archive").mkdir()
    (root / "handoff/line.md").rename(root / "handoff/archive/line.md")
    (root / "handoff/archive/line.md").write_text("closed\n" + _token_line(), encoding="utf-8")
    (data_repo / "claude/settings.json").write_text('{"theme": "dark"}\n', encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("claude") == 0
    assert "memory/handoff/line.md" in git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")


def test_a_backslash_in_a_root_file_name_is_not_a_memory_path() -> None:
    """Git paths use /; on POSIX a backslash is part of the name, not a folder."""
    assert push_preflight._held_notes(["memory\\deploy.md"]) == set()


def test_a_memory_push_without_a_terminal_says_to_add_force(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Two Windows machines, 2026-10-27: an agent saw only "Cancelled" and pushed nothing."""
    import builtins
    import sys

    root = tracked_memory(data_repo)
    (root / "MEMORY.md").write_text("# Notes\n- unpushed\n", encoding="utf-8")

    def eof(prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr(builtins, "input", eof)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)

    assert push.do_push("memory") == 1
    out = capsys.readouterr().out
    # 前後都是中文,這一句也要是:agent 照著唸給使用者的就是這行
    assert "沒有終端機" in out and "加 --yes 重新執行" in out and "No terminal" not in out
    assert git(data_repo, "rev-list", "--count", "origin/main..HEAD") == "0"


def test_only_the_reviewed_note_is_waived(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--allow-secrets waives the whole push; a real key elsewhere would go with the false positive."""
    root = tracked_memory(data_repo)
    (root / "topics").mkdir()
    (root / "topics/rule.md").write_text("the rule flags `token:` " + _token_line(), encoding="utf-8")
    _write_secret_note(data_repo, _token_line())
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory", allowed_secret_paths=frozenset({"memory/topics/rule.md"})) == 0

    pushed = git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")
    assert "memory/topics/rule.md" in pushed
    assert SECRET_NOTE not in pushed
    assert _untracked(data_repo) == [SECRET_NOTE]


def test_memory_push_takes_reviewed_paths_on_the_command_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config.commands import memory as memory_command

    seen = {}

    def fake_push(scope, **kwargs):
        seen.update(kwargs)
        return 1

    monkeypatch.setattr(push, "do_push", fake_push)
    memory_command.run_memory(["push", "--allow-secret-path", "memory\\handoff\\a.md",
                        "--allow-secret-path", "memory/topics/b.md"])

    assert seen["allowed_secret_paths"] == {"memory/handoff/a.md", "memory/topics/b.md"}
    assert seen["allow_secrets"] is False


def _shared_memory_link(repo: Path) -> Path:
    """~/.claude/shared-memory points at the data repository's memory directory."""
    link = Path.home() / ".claude/shared-memory"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(repo / "memory", target_is_directory=True)
    except OSError:
        pytest.skip("this machine cannot create a symbolic link")
    return link


@pytest.mark.parametrize("spelling", ["link", "real"])
def test_an_absolute_path_waives_the_note_it_names(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, spelling: str,
) -> None:
    """2026-12-10: the session hint was copied as an absolute path and silently matched nothing."""
    tracked_memory(data_repo)
    _write_secret_note(data_repo, _token_line())
    relative = SECRET_NOTE.split("/", 1)[1]
    base = _shared_memory_link(data_repo) if spelling == "link" else data_repo / "memory"
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory", allowed_secret_paths=frozenset({str(base / relative)})) == 0

    assert SECRET_NOTE in git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")


def test_a_waived_renamed_note_takes_its_old_name_with_it(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Waiving the new name must not leave the old name held back on its own."""
    tracked_memory(data_repo)
    old = data_repo / SECRET_NOTE.replace(".done.md", ".md")
    old.parent.mkdir(parents=True)
    old.write_text("journal line\n", encoding="utf-8")
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "journal")
    git(data_repo, "push")
    old.unlink()
    _write_secret_note(data_repo, "journal line\n" + _token_line())
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 0

    pushed = git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")
    assert SECRET_NOTE in pushed
    assert SECRET_NOTE.replace(".done.md", ".md") not in pushed
    assert _untracked(data_repo) == []


@pytest.mark.parametrize("waived", ["claude/settings.json", "memory/../claude/settings.json", "outside"])
def test_a_waiver_outside_the_notebook_is_refused(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], waived: str,
) -> None:
    """The waiver skips a credential check: a path it cannot place is an error, not a no-op."""
    tracked_memory(data_repo)
    _write_secret_note(data_repo, _token_line())
    if waived == "outside":
        waived = str(tmp_path / "elsewhere.md")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory", allowed_secret_paths=frozenset({waived})) == 1

    assert "--allow-secret-path" in capsys.readouterr().err
    assert git(data_repo, "rev-list", "--count", "HEAD..origin/main") == "0"
    assert SECRET_NOTE not in git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")


def _remote_commit(repo: Path, tmp_path: Path, path: str, text: str) -> None:
    """Another machine pushes a commit the local repository has not fetched."""
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", "-q", git(repo, "remote", "get-url", "origin"), str(other)],
        check=True,
    )
    git(other, "config", "user.name", "Other")
    git(other, "config", "user.email", "other@example.com")
    target = other / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    git(other, "add", path)
    git(other, "commit", "-m", "from another machine")
    git(other, "push")


def test_a_memory_push_behind_the_remote_fast_forwards_first(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Behind with nothing of its own committed, a memory push used to stop and ask for a pull."""
    root = tracked_memory(data_repo)
    _remote_commit(data_repo, tmp_path, "memory/topics/other.md", "from another machine\n")
    (root / "MEMORY.md").write_text("# Notes\n- local\n", encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory") == 0

    pushed = git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")
    assert "memory/topics/other.md" in pushed
    assert git(data_repo, "show", "origin/main:memory/MEMORY.md") == "# Notes\n- local"


def test_a_memory_push_behind_on_the_same_note_merges_both_sides(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """It used to stop here and ask for a pull, which refused the same overlap."""
    root = tracked_memory(data_repo)
    _remote_commit(data_repo, tmp_path, "memory/MEMORY.md", "# Notes\n- remote\n")
    (root / "MEMORY.md").write_text("# Notes\n- local\n", encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory") == 0

    pushed = git(data_repo, "show", "origin/main:memory/MEMORY.md")
    assert "- local" in pushed and "- remote" in pushed


def test_a_tool_push_behind_the_remote_still_asks_for_a_pull(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A tool's settings are applied from the repository: catching up is the user's call."""
    _remote_commit(data_repo, tmp_path, "claude/other.json", "{}\n")
    (data_repo / "claude/settings.json").write_text('{"theme": "dark"}\n', encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("claude") == 1
    assert git(data_repo, "rev-list", "--count", "HEAD..origin/main") == "1"


def _published_secret_note(repo: Path) -> Path:
    """A note whose token line already went out (a waiver pushed it earlier)."""
    tracked_memory(repo)
    note = _write_secret_note(repo, "journal\n" + _token_line())
    git(repo, "add", "memory")
    git(repo, "commit", "-m", "waived")
    git(repo, "push")
    return note



def test_a_new_token_line_in_a_published_note_is_still_held(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = _published_secret_note(data_repo)
    with note.open("a", encoding="utf-8") as handle:
        handle.write("OTHER_TOKEN=" + "zz9" * 6 + "\n")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert autopush.held_notes() == [SECRET_NOTE]
    push.do_push("memory")
    assert "OTHER_TOKEN" not in git(data_repo, "show", f"origin/main:{SECRET_NOTE}")


@pytest.mark.parametrize(("published", "fresh"), [
    # 比對到的那行只有開頭,值在下面幾行:那行早就在遠端,不代表新的值也是
    ("-----BEGIN " + "PRIVATE KEY-----\nold\n", "-----BEGIN " + "PRIVATE KEY-----\nMIIfresh" + "Q" * 20 + "\n"),
    ("token: |\n  old\n", "token: |\n  " + "fresh" + "9" * 12 + "\n"),
    ('"token":\n  "old"\n', '"token":\n  "' + "fresh" + "9" * 12 + '"\n'),
])
def test_a_published_header_does_not_let_a_new_value_through(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, published: str, fresh: str,
) -> None:
    tracked_memory(data_repo)
    old = data_repo / "memory/topics/old.md"
    old.parent.mkdir(parents=True)
    old.write_text(published, encoding="utf-8")
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "old")
    git(data_repo, "push")
    _write_secret_note(data_repo, fresh)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert autopush.held_notes() == [SECRET_NOTE]
    push.do_push("memory")
    assert SECRET_NOTE not in git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")


def test_status_still_reports_a_credential_already_on_the_remote(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Holding back skips published lines; the audit in memory status does not."""
    from ai_config import memory_index, memory_paths

    _published_secret_note(data_repo)
    monkeypatch.setattr(memory_paths, "SCRIPT_DIR", data_repo)

    assert SECRET_NOTE.split("/", 1)[1] in memory_index.secret_notes()



def test_a_longer_value_sharing_a_published_prefix_is_still_held(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _published_secret_note(data_repo)
    later = data_repo / "memory/projects/o--r/journal/today-2026-10-20.md"
    later.write_text(_token_line().strip() + "XYZ789\n", encoding="utf-8")

    assert autopush.held_notes() == ["memory/projects/o--r/journal/today-2026-10-20.md"]


def test_the_catch_up_does_not_overwrite_an_ignored_local_file(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Review 2026-12-10: git's fast-forward overwrites ignored files without a word."""
    root = tracked_memory(data_repo)
    journal = root / "projects/o--r/journal/today.md"
    journal.parent.mkdir(parents=True)
    journal.write_text("this machine's unsynced journal\n", encoding="utf-8")
    (data_repo / ".git/info/exclude").write_text("journal/\n", encoding="utf-8")
    _remote_commit(data_repo, tmp_path, "memory/projects/o--r/journal/today.md", "other machine\n")
    (root / "MEMORY.md").write_text("# Notes\n- local\n", encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory") == 1

    assert journal.read_text(encoding="utf-8") == "this machine's unsynced journal\n"
    assert git(data_repo, "rev-list", "--count", "HEAD..origin/main") == "1"


@pytest.mark.parametrize(("published", "fresh"), [
    # 審查 2026-12-10:只比值的第一個詞,後面接著的新值就一起推出去
    ("token=" + "none\n", "token=" + "none Zq81RealNewTokenValue\n"),
    ("password: " + "correct\n", "password: " + "correct pony battery staple\n"),
    ("api_key=" + "OLDKEY123\n", "api_key=" + "OLDKEY123`NEWKEY456`\n"),
])
def test_a_new_value_after_a_published_one_is_still_held(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, published: str, fresh: str,
) -> None:
    tracked_memory(data_repo)
    old = data_repo / "memory/topics/old.md"
    old.parent.mkdir(parents=True)
    old.write_text(published, encoding="utf-8")
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "old")
    git(data_repo, "push")
    _write_secret_note(data_repo, fresh)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert autopush.held_notes() == [SECRET_NOTE]
    push.do_push("memory")
    assert SECRET_NOTE not in git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")


def test_a_waiver_for_a_note_that_does_not_exist_stops_the_push(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A waiver must name a note that is there to review."""
    tracked_memory(data_repo)
    _write_secret_note(data_repo, _token_line())
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    waived = frozenset({"memory/projects/o--r/journal/later.md"})
    assert push.do_push("memory", allowed_secret_paths=waived) == 1
    assert "no such note" in capsys.readouterr().err


def test_new_credentials_in_a_rotation_log_are_held(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Third review round (agy): with exemptions these six went to the remote, no waiver given."""
    tracked_memory(data_repo)
    # 遠端先有這幾段(以前放行過):例外就是拿它們當作「已推出」
    old = data_repo / "memory/topics/old.md"
    old.parent.mkdir(parents=True)
    old.write_text("\n".join([
        "`api_key=OLDKEY123`", "Authorization: Bearer <token>", '"secret": {',
        "-----begin " + "private key-----", "token: `wrangler secret put <NAME>`",
    ]) + "\n", encoding="utf-8")
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "waived earlier")
    git(data_repo, "push")
    note = "\n".join([
        "1. Replaced `api_key=OLDKEY123` with `NEW_REAL_CREDENTIAL_" + "ALPHA_998877`",
        "2. Authorization: Bearer <token> NEW_REAL_CREDENTIAL_" + "BETA_998877",
        '3. "secret": {', '  "prod": "NEW_REAL_CREDENTIAL_' + 'GAMMA_998877"', "}",
        "4. -----begin " + "private key-----",
        "MIIEvQ" + "IBADANBgkq" + "hkiG9w0" + "998877",
        "-----end private key-----",
        "5. token: `wrangler secret put " + "ZxQwErTyNewRealSecretDelta`",
    ]) + "\n"
    _write_secret_note(data_repo, note)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert autopush.held_notes() == [SECRET_NOTE]
    push.do_push("memory")
    assert SECRET_NOTE not in git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")


@pytest.mark.parametrize("layout", ["file-then-dir", "dir-then-file", "symlink-local", "symlink-incoming"])
def test_the_catch_up_refuses_every_way_of_losing_an_ignored_file(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, layout: str,
) -> None:
    """Third review round (agy): path-prefix collisions and symlinks slipped past the exact-path check."""
    root = tracked_memory(data_repo)
    (data_repo / ".git/info/exclude").write_text("local*\n", encoding="utf-8")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "remote.git"), str(other)], check=True)
    git(other, "config", "user.name", "O")
    git(other, "config", "user.email", "o@example.com")
    if layout == "file-then-dir":
        (root / "local").write_text("precious\n", encoding="utf-8")
        (other / "memory/local").mkdir()
        (other / "memory/local/note.md").write_text("x\n", encoding="utf-8")
        kept = root / "local"
    elif layout == "dir-then-file":
        (root / "localdir").mkdir()
        (root / "localdir/precious.md").write_text("precious\n", encoding="utf-8")
        (other / "memory/localdir").write_text("x\n", encoding="utf-8")
        kept = root / "localdir/precious.md"
    elif layout == "symlink-local":
        (root / "target.txt").write_text("same\n", encoding="utf-8")
        try:
            (root / "locallink").symlink_to("target.txt")
        except OSError:
            pytest.skip("no symlinks here")
        (other / "memory/locallink").write_text("same\n", encoding="utf-8")
        kept = root / "locallink"
    else:
        (root / "localfile").write_text("target.txt", encoding="utf-8")
        try:
            (other / "memory/localfile").symlink_to("target.txt")
        except OSError:
            pytest.skip("no symlinks here")
        kept = root / "localfile"
    git(other, "add", "-f", "memory")
    git(other, "commit", "-m", "from another machine")
    git(other, "push")
    before = kept.is_symlink(), kept.read_bytes() if kept.exists() else None
    (root / "MEMORY.md").write_text("# Notes\n- local\n", encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory") == 1

    assert (kept.is_symlink(), kept.read_bytes() if kept.exists() else None) == before
    assert git(data_repo, "rev-list", "--count", "HEAD..origin/main") == "1"


def test_a_memory_push_does_not_catch_up_on_a_tools_settings(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Catching up on claude/ moves the repository past what this machine applied: pull's job."""
    root = tracked_memory(data_repo)
    _remote_commit(data_repo, tmp_path, "claude/CLAUDE.md", "v2 from remote\n")
    (root / "MEMORY.md").write_text("# Notes\n- local\n", encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory") == 1
    assert git(data_repo, "rev-list", "--count", "HEAD..origin/main") == "1"


@pytest.mark.parametrize("kind", ["directory", "ignored", "escaping-link", "dangling-link"])
def test_a_waiver_must_name_a_regular_synced_note(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    root = tracked_memory(data_repo)
    _write_secret_note(data_repo, _token_line())
    (root / "topics").mkdir()
    if kind == "directory":
        waived = "memory/topics"
    elif kind == "ignored":
        (data_repo / ".git/info/exclude").write_text("local.md\n", encoding="utf-8")
        (root / "local.md").write_text("x\n", encoding="utf-8")
        waived = "memory/local.md"
    else:
        try:
            target = "../claude/settings.json" if kind == "escaping-link" else "missing.md"
            (root / "link.md").symlink_to(target)
        except OSError:
            pytest.skip("no symlinks here")
        waived = "memory/link.md"
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory", allowed_secret_paths=frozenset({waived})) == 1
    assert SECRET_NOTE not in git(data_repo, "ls-tree", "-r", "--name-only", "origin/main")


def test_a_waiver_does_not_outlive_its_push(data_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracked_memory(data_repo)
    _write_secret_note(data_repo, _token_line())
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: False)

    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 1
    assert not push_preflight._ALLOWED_SECRET_PATHS


def _other_clone(tmp_path: Path) -> Path:
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "remote.git"), str(other)], check=True)
    git(other, "config", "user.name", "O")
    git(other, "config", "user.email", "o@example.com")
    return other


def _push_from(other: Path, path: str, data: bytes) -> None:
    target = other / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    git(other, "add", "-f", path)
    git(other, "commit", "-m", f"add {path}")
    git(other, "push")


def test_the_catch_up_does_not_write_into_an_ignored_nested_repository(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Final review (agy): ls-files lists an ignored directory holding a .git as one `dir/` entry."""
    root = tracked_memory(data_repo)
    (data_repo / ".git/info/exclude").write_text("local*\n", encoding="utf-8")
    nested = root / "localrepo"
    nested.mkdir()
    git(nested, "init", "-q")
    (nested / "note.md").write_text("mine\n", encoding="utf-8")
    _push_from(_other_clone(tmp_path), "memory/localrepo/note.md", b"theirs\n")
    (root / "MEMORY.md").write_text("# Notes\n- local\n", encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory") == 1
    assert (nested / "note.md").read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize("case", ["crlf", "mode", "unreadable"])
def test_the_catch_up_leaves_an_ignored_file_with_the_same_text_alone(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str,
) -> None:
    """Final review (Codex, agy): same text was let through and its line endings or mode rewritten."""
    import os
    import stat

    root = tracked_memory(data_repo)
    (data_repo / ".git/info/exclude").write_text("local*\n", encoding="utf-8")
    local = root / "local.md"
    local.write_bytes(b"ordinary\r\n" if case == "crlf" else b"ordinary\n")
    os.chmod(local, 0o600 if case == "mode" else 0o000 if case == "unreadable" else 0o644)
    if case == "unreadable" and os.access(local, os.R_OK):
        pytest.skip("permissions are not enforced here")
    before = stat.S_IMODE(local.stat().st_mode)
    _push_from(_other_clone(tmp_path), "memory/local.md", b"ordinary\n")
    (root / "MEMORY.md").write_text("# Notes\n- local\n", encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    try:
        assert push.do_push("memory") == 1
        assert stat.S_IMODE(local.stat().st_mode) == before
    finally:
        os.chmod(local, 0o644)
    assert local.read_bytes() == (b"ordinary\r\n" if case == "crlf" else b"ordinary\n")


def test_the_catch_up_merges_the_commit_it_checked(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Final review (agy, Codex): a fetch between the scope check and the merge brought in claude/."""
    root = tracked_memory(data_repo)
    other = _other_clone(tmp_path)
    _push_from(other, "memory/topics/remote.md", b"note\n")
    git(data_repo, "fetch", "-q")
    checked = push_preflight._incoming_only_memory

    def check_then_race(target: str) -> bool:
        answer = checked(target)
        _push_from(other, "claude/CLAUDE.md", b"v2 from remote\n")
        git(data_repo, "fetch", "-q")
        return answer

    monkeypatch.setattr(push_preflight, "_incoming_only_memory", check_then_race)
    monkeypatch.setattr(push_preflight, "_run_repo_git", lambda *a, **k: (
        sync._run_repo_git(*a, **k) if a[:1] != ("fetch",) else subprocess.CompletedProcess(a, 0, "", "")
    ))
    (root / "MEMORY.md").write_text("# Notes\n- local\n", encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    push.do_push("memory")

    assert not (data_repo / "claude/CLAUDE.md").exists()
    # 快轉到的是檢查過的那一個 commit
    assert (data_repo / "memory/topics/remote.md").is_file()


def test_an_interrupted_step_aside_puts_back_what_it_moved(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Final review (Codex): Ctrl-C between two moves lost the first file."""
    from ai_config import identical_incoming

    tracked_memory(data_repo)
    other = _other_clone(tmp_path)
    for name in ("a.md", "b.md"):
        (other / "memory" / name).write_text(f"{name}\n", encoding="utf-8")
        (data_repo / "memory" / name).write_text(f"{name}\n", encoding="utf-8")
    git(other, "add", "memory")
    git(other, "commit", "-m", "two notes")
    git(other, "push")
    git(data_repo, "fetch", "-q")
    target = git(data_repo, "rev-parse", "origin/main")
    real_unlink = Path.unlink
    calls = []

    def interrupt_second(self: Path, *args, **kwargs) -> None:
        calls.append(self.name)
        if len(calls) == 2:
            raise KeyboardInterrupt
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", interrupt_second)
    with pytest.raises(KeyboardInterrupt):
        identical_incoming.step_aside_identical(data_repo, target)
    monkeypatch.setattr(Path, "unlink", real_unlink)

    assert (data_repo / "memory/a.md").read_text(encoding="utf-8") == "a.md\n"
    assert (data_repo / "memory/b.md").read_text(encoding="utf-8") == "b.md\n"


def test_a_waiver_covers_only_the_version_that_was_read(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Final review (Claude): an unpushed commit's older version of the note went with the waiver."""
    root = tracked_memory(data_repo)
    note = root / "topics/n.md"
    note.parent.mkdir()
    note.write_text(_token_line(), encoding="utf-8")
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "real key")
    note.write_text("the rule flags `token:` " + "token: `$X` " + _token_line().replace("abc", "xyz"), encoding="utf-8")
    git(data_repo, "commit", "-am", "false positive")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory", allowed_secret_paths=frozenset({"memory/topics/n.md"})) == 1
    assert git(data_repo, "rev-list", "--count", "origin/main..HEAD") == "2"


def test_waiver_does_not_follow_edits_before_staging(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracked_memory(data_repo)
    note = _write_secret_note(data_repo, CJS)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    stage = push_publish._stage_push_changes

    def append_before_staging(*args, **kwargs):
        note.write_text(CJS + _token_line(), encoding="utf-8")
        return stage(*args, **kwargs)

    monkeypatch.setattr(push_publish, "_stage_push_changes", append_before_staging)
    push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE}))
    assert SECRET_NOTE not in _pushed(data_repo)
    assert _token_line() in note.read_text(encoding="utf-8")
    assert not (data_repo / "memory/.secret-reviewed").exists()


def test_shell_default_does_not_mask_a_token_in_the_name(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracked_memory(data_repo)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    token = "ghp_" + "A1" * 18
    _quote(data_repo, f"`{token}:-admin`\n")
    push.do_push("memory")
    assert QUOTING_NOTE not in _pushed(data_repo)


def test_reviewed_yaml_alias_does_not_exempt_another_anchor_value(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracked_memory(data_repo)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    alias = "password: *pw\n"
    _write_secret_note(data_repo, "config: &pw example\n" + alias)
    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 0
    _quote(data_repo, "config: &pw Fixture9\n" + alias)
    push.do_push("memory")
    assert QUOTING_NOTE not in _pushed(data_repo)


def test_an_interrupted_step_aside_keeps_notes_saved_meanwhile(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Delta review (Codex): undo wrote the set-aside bytes over notes saved during the step-aside."""
    from ai_config import identical_incoming

    tracked_memory(data_repo)
    other = _other_clone(tmp_path)
    for name in ("a.md", "b.md"):
        (other / "memory" / name).write_text("ordinary\n", encoding="utf-8")
        (data_repo / "memory" / name).write_text("ordinary\n", encoding="utf-8")
    git(other, "add", "memory")
    git(other, "commit", "-m", "two notes")
    git(other, "push")
    git(data_repo, "fetch", "-q")
    target = git(data_repo, "rev-parse", "origin/main")
    real_unlink = Path.unlink
    calls = []

    def save_then_interrupt(self: Path, *args, **kwargs) -> None:
        calls.append(self.name)
        if len(calls) == 2:
            (data_repo / "memory/a.md").write_text("new local revision\n", encoding="utf-8")
            (data_repo / "memory/b.md").write_text("another local revision\n", encoding="utf-8")
            raise KeyboardInterrupt
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", save_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        identical_incoming.step_aside_identical(data_repo, target)
    monkeypatch.setattr(Path, "unlink", real_unlink)

    assert (data_repo / "memory/a.md").read_text(encoding="utf-8") == "new local revision\n"
    assert (data_repo / "memory/b.md").read_text(encoding="utf-8") == "another local revision\n"


def test_a_waiver_covers_the_read_version_in_a_crlf_checkout(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delta review (Codex): with core.autocrlf the worktree bytes never equal the committed blob."""
    root = tracked_memory(data_repo)
    git(data_repo, "config", "core.autocrlf", "true")
    note = root / "topics/n.md"
    note.parent.mkdir()
    note.write_bytes(("the rule flags " + _token_line()).encode())
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "false positive")
    # 讓 git 自己重新 checkout:Windows 上就是這樣拿到 CRLF 的工作區檔案
    note.unlink()
    git(data_repo, "checkout", "--", "memory/topics/n.md")
    assert note.read_bytes().endswith(b"\r\n")
    assert git(data_repo, "status", "--porcelain") == ""
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory", allowed_secret_paths=frozenset({"memory/topics/n.md"})) == 0


def test_a_hint_for_a_name_with_control_characters_is_not_a_broken_command(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Delta review (Codex): the escaped name pasted back named a different file."""
    root = tracked_memory(data_repo)
    try:
        (root / "tab\tnote.md").write_text(_token_line(), encoding="utf-8")
    except OSError:
        pytest.skip("this file system refuses the name")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    push.do_push("memory")

    out = capsys.readouterr()
    assert "--allow-secret-path" not in out.out
    assert "rename it" in out.out + out.err


def _crlf_blob_on_an_autocrlf_checkout(repo: Path, path: str, text: bytes) -> Path:
    """A note committed with CRLF inside the blob, checked out where core.autocrlf is on."""
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text)
    git(repo, "add", path)
    git(repo, "commit", "-m", "crlf note")
    git(repo, "push")
    git(repo, "config", "core.autocrlf", "true")
    target.unlink()
    git(repo, "checkout", "--", path)
    assert git(repo, "status", "--porcelain") == ""
    return target


def test_undo_restores_an_edit_to_a_note_whose_blob_has_crlf(
    data_repo: Path, tmp_path: Path,
) -> None:
    """Last delta review (Claude): hashing the checkout misjudged a CRLF blob and dropped the edit."""
    from ai_config import identical_incoming

    tracked_memory(data_repo)
    note = _crlf_blob_on_an_autocrlf_checkout(data_repo, "memory/n.md", b"a\r\n")
    other = _other_clone(tmp_path)
    (other / "memory/n.md").write_bytes(b"a\r\nx\r\n")
    git(other, "commit", "-am", "same edit")
    git(other, "push")
    git(data_repo, "fetch", "-q")
    note.write_bytes(b"a\r\nx\r\n")

    aside = identical_incoming.step_aside_identical(data_repo, git(data_repo, "rev-parse", "origin/main"))
    assert aside.paths == ["memory/n.md"]
    aside.undo()

    assert note.read_bytes() == b"a\r\nx\r\n"


def test_a_waiver_covers_a_note_whose_blob_has_crlf(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tracked_memory(data_repo)
    git(data_repo, "config", "core.autocrlf", "false")
    note = root / "topics/n.md"
    note.parent.mkdir()
    note.write_bytes(("the rule flags " + _token_line()).replace("\n", "\r\n").encode())
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "false positive")
    git(data_repo, "config", "core.autocrlf", "true")
    note.unlink()
    git(data_repo, "checkout", "--", "memory/topics/n.md")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory", allowed_secret_paths=frozenset({"memory/topics/n.md"})) == 0


def test_a_name_with_a_full_width_space_still_gets_the_waiver_line(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tracked_memory(data_repo)
    (root / "會議　筆記.md").write_text(_token_line(), encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    push.do_push("memory")

    assert "--allow-secret-path" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["interrupted-after-checkout", "checkout-removed-then-failed"])
def test_undo_restores_an_edit_the_checkout_touched_before_it_was_recorded(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str,
) -> None:
    """Round-5 review (Claude): the step had no record of the checkout, so undo skipped it."""
    from ai_config import identical_incoming

    root = tracked_memory(data_repo)
    note = root / "n.md"
    note.write_text("a\n", encoding="utf-8")
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-m", "note")
    git(data_repo, "push")
    other = _other_clone(tmp_path)
    (other / "memory/n.md").write_text("a\nb\n", encoding="utf-8")
    git(other, "commit", "-am", "same edit")
    git(other, "push")
    git(data_repo, "fetch", "-q")
    note.write_text("a\nb\n", encoding="utf-8")
    real_git = identical_incoming._git

    def checkout_goes_wrong(root_dir: Path, *args: str):
        if args[:1] != ("checkout",):
            return real_git(root_dir, *args)
        if failure == "interrupted-after-checkout":
            real_git(root_dir, *args)
            raise KeyboardInterrupt
        note.unlink()
        return subprocess.CompletedProcess(args, 1, b"", b"smudge failed")

    monkeypatch.setattr(identical_incoming, "_git", checkout_goes_wrong)
    target = git(data_repo, "rev-parse", "origin/main")
    if failure == "interrupted-after-checkout":
        with pytest.raises(KeyboardInterrupt):
            identical_incoming.step_aside_identical(data_repo, target)
    else:
        identical_incoming.step_aside_identical(data_repo, target)

    assert note.read_text(encoding="utf-8") == "a\nb\n"


@pytest.mark.parametrize("name", ["a\\b.md", None])
def test_the_hint_prints_no_waiver_line_that_cannot_work(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    name: "str | None",
) -> None:
    """Round-5 review (Claude): a backslash turned into /, and only old names gave an empty line."""
    import os

    root = tracked_memory(data_repo)
    if name is None:
        moved = root / "topics/old.md"
        moved.parent.mkdir()
        moved.write_text("deploy notes\n" * 8, encoding="utf-8")
        git(data_repo, "add", "memory")
        git(data_repo, "commit", "-m", "note")
        git(data_repo, "push")
        archived = root / "archive/old.md"
        archived.parent.mkdir()
        moved.rename(archived)
        archived.write_text("deploy notes\n" * 8 + _token_line(), encoding="utf-8")
        # 新名也不見(例如又被清掉):被擋的只剩舊名
        monkeypatch.setattr(os.path, "lexists", lambda path: False)
    else:
        if os.name == "nt":
            pytest.skip("Windows file names cannot hold a backslash")
        (root / name).write_text(_token_line(), encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    push.do_push("memory")

    out = capsys.readouterr().out
    assert "--allow-secret-path" not in out
    assert "memory push  --yes" not in out


# ─── a line someone reviewed is not held again elsewhere ───────

# 12/07 的 openVman 日誌，12/10、12/12 的日誌引用了同一句,每天都被擋、手動放行了 4 次
GRAFANA = "Grafana admin 疑舊 compose 預設 `GRAFANA_PASSWORD:-admin`(DB 6/16 建)\n"
# source-evaluation.md:講 .cjs 被誤判的那一行
CJS = "推送被憑證檢查擋(.cjs 程式碼裡的 `token =`,誤判),等使用者放行\n"
QUOTING_NOTE = "memory/projects/o--r/journal/today-2026-12-12.done.md"


def _quote(repo: Path, text: str) -> None:
    note = repo / QUOTING_NOTE
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(text, encoding="utf-8")


def _pushed(repo: Path) -> str:
    return git(repo, "ls-tree", "-r", "--name-only", "origin/main")


def test_a_shell_default_written_in_a_note_is_not_a_credential(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracked_memory(data_repo)
    _quote(data_repo, GRAFANA)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory") == 0
    assert QUOTING_NOTE in _pushed(data_repo)


def test_a_reviewed_line_in_another_note_is_not_held_again(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-12-14: journals quote the day before; one waiver per file meant a waiver every day."""
    tracked_memory(data_repo)
    _write_secret_note(data_repo, CJS)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 0

    _quote(data_repo, "# 昨天\n" + CJS)
    assert push.do_push("memory") == 0

    assert QUOTING_NOTE in _pushed(data_repo)
    assert "memory/.secret-reviewed" in _pushed(data_repo)


@pytest.mark.parametrize("later", [
    'password = "Tr0ub4dor&3Real"\n',
    'password = "example of config" Hunter2Xy9\n',
    '"api_key": "abcREAL123456"\n',
])
def test_a_reviewed_key_does_not_let_a_new_value_through(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, later: str,
) -> None:
    """Review 1.0.181: remembering `password =` alone let every later password through."""
    tracked_memory(data_repo)
    _write_secret_note(data_repo, 'password = "example of config"\n"api_key": "x"\n')
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 0

    _quote(data_repo, later)
    push.do_push("memory")

    assert QUOTING_NOTE not in _pushed(data_repo)


def test_only_what_was_pushed_is_remembered(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 1.0.181: a line appended to the note while the push ran was hashed as reviewed."""
    from ai_config import push_preflight, safety

    tracked_memory(data_repo)
    note = _write_secret_note(data_repo, CJS)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 0

    note.write_text(CJS + _token_line(), encoding="utf-8")
    push_preflight.remember_reviewed_lines(frozenset({SECRET_NOTE}))

    reviewed = safety.reviewed_keys(data_repo)
    assert safety.carries_unreviewed_secret(_token_line().encode(), reviewed)
    assert not safety.carries_unreviewed_secret(CJS.encode(), reviewed)


def test_a_waiver_on_a_push_without_notes_remembers_nothing(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracked_memory(data_repo)
    _write_secret_note(data_repo, CJS)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    # 這裡只看放行清單;真的收集會讀這台的 live 設定
    patch_push(monkeypatch, "_init_tools", lambda tool: True)

    push.do_push("claude", allowed_secret_paths=frozenset({SECRET_NOTE}))

    assert not (data_repo / "memory/.secret-reviewed").exists()


def test_line_matching_rules() -> None:
    from ai_config import safety

    reviewed = safety.reviewed_keys_of([CJS.encode()])
    assert not safety.carries_unreviewed_secret(b"  " + CJS.encode(), reviewed)
    assert safety.carries_unreviewed_secret(CJS.replace("`token =`", "`token = Zq9`").encode(), reviewed)
    # 跨行才成立的比對沒有一行可以對得上:照樣算
    assert safety.carries_unreviewed_secret(b"password:\n  hunter2X9\n", reviewed)
    # shell 預設值例外只認公開的預設與佔位詞
    assert safety.carries_unreviewed_secret(b"`DB_PASSWORD:-s3cr3tXy9`\n", frozenset())
    assert not safety.carries_unreviewed_secret(b"`DB_PASSWORD:-admin`\n", frozenset())


def test_a_linked_reviewed_list_is_ignored(tmp_path: Path) -> None:
    from ai_config import safety

    real = tmp_path / "elsewhere"
    real.write_text(safety.reviewed_keys_of([CJS.encode()]).__iter__().__next__() + "\n", encoding="utf-8")
    target = tmp_path / safety.REVIEWED_FILE
    target.parent.mkdir(parents=True)
    try:
        target.symlink_to(real)
    except OSError:
        pytest.skip("this machine cannot create a symbolic link")
    assert safety.reviewed_keys(tmp_path) == frozenset()


# 在執行時才組出來:原始碼裡的私鑰開頭會被 gitleaks 擋下
PEM = "-----BEGIN OPENSSH " + "PRIVATE KEY-----"


@pytest.mark.parametrize(("reviewed_text", "later"), [
    # 第二家審查(Codex):key 在行尾、值在下一行，只看第一行就放過
    ("password:\n", "password:\n  Fixture9Real\n"),
    (PEM + "\n", PEM + "\nb3BlbnNzaC1rZXk\n"),
    (f"`{PEM}`\n", f"`{PEM}`\nb3BlbnNzaC1rZXk\n"),
    # 跨行的比對被放行過的另一行遮掉
    (CJS, CJS + "authorization: Bearer\nFixture9Real\n"),
])
def test_a_match_that_reaches_past_a_reviewed_line_is_held(reviewed_text: str, later: str) -> None:
    from ai_config import safety

    reviewed = safety.reviewed_keys_of([reviewed_text.encode()])
    assert safety.carries_unreviewed_secret(later.encode(), reviewed)


def test_the_record_reads_the_upstream_commit_not_a_newer_local_one(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second review 1.0.181: a local commit made after the push was read as the pushed version."""
    from ai_config import push_preflight, safety

    tracked_memory(data_repo)
    note = _write_secret_note(data_repo, CJS)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 0
    note.write_text(CJS + _token_line(), encoding="utf-8")
    git(data_repo, "commit", "-qam", "local only")

    push_preflight.remember_reviewed_lines(frozenset({SECRET_NOTE}))

    assert safety.carries_unreviewed_secret(_token_line().encode(), safety.reviewed_keys(data_repo))


def test_outside_the_notes_the_shell_default_is_still_held(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import memory_index, paths

    monkeypatch.setattr(paths, "SCRIPT_DIR", data_repo)
    outside = data_repo / "claude" / "test.md"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text(GRAFANA, encoding="utf-8")

    assert memory_index.carries_secret(outside)


@pytest.mark.parametrize("first", ["password: |", "password: >-", "password: # demo", "password: \\\\", "password: {"])
def test_a_reviewed_line_whose_value_starts_on_the_next_line_exempts_nothing(first: str) -> None:
    """Second review 1.0.181: a YAML block or comment after the key is not the value."""
    from ai_config import safety

    reviewed = safety.reviewed_keys_of([f"{first}\n".encode()])
    assert safety.carries_unreviewed_secret(f"{first}\n  Fixture9Real\n".encode(), reviewed)


def test_the_record_reads_the_commit_this_push_sent_not_a_later_upstream(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second review 1.0.181: another clone pushed before the record and its version was remembered."""
    from ai_config import push_preflight, safety

    tracked_memory(data_repo)
    note = _write_secret_note(data_repo, CJS)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    sent = {}
    real = push_preflight.remember_reviewed_lines

    def later_upstream(paths):
        sent["sha"] = push_preflight._PUSHED_SHA
        # 推完、記錄前，另一份 clone 推了同一份筆記的新版
        note.write_text(CJS + _token_line(), encoding="utf-8")
        git(data_repo, "commit", "-qam", "other clone")
        git(data_repo, "push", "-q")
        real(paths)

    monkeypatch.setattr(push_preflight, "remember_reviewed_lines", later_upstream)
    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 0

    assert sent["sha"]
    assert safety.carries_unreviewed_secret(_token_line().encode(), safety.reviewed_keys(data_repo))


@pytest.mark.parametrize("first", ["password: !!str |", "password: &pw |-", "password: !secret abc", "  token: Zq9 >"])
def test_a_reviewed_line_followed_by_a_deeper_line_exempts_nothing(first: str) -> None:
    """Third review 1.0.181: YAML tags and anchors hid a block value; any continuation now counts."""
    from ai_config import safety

    reviewed = safety.reviewed_keys_of([f"{first}\n".encode()])
    assert safety.carries_unreviewed_secret(f"{first}\n      Fixture9Real\n".encode(), reviewed)
    # 同一行後面沒有更深的下一行，才算這一行自己就是全部
    assert not safety.carries_unreviewed_secret(f"{first}\nnext: line\n".encode(), reviewed) or "|" in first


def test_a_commit_slipped_in_before_git_push_is_not_remembered(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Third review 1.0.181: HEAD was read, a commit landed, git push sent that one."""
    from ai_config import push_publish, safety

    tracked_memory(data_repo)
    note = _write_secret_note(data_repo, CJS)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    real = push_publish._run_repo_git

    def slip(*args, **kwargs):
        if args[:1] == ("push",):
            note.write_text(CJS + _token_line(), encoding="utf-8")
            git(data_repo, "commit", "-qam", "slipped in")
        return real(*args, **kwargs)

    monkeypatch.setattr(push_publish, "_run_repo_git", slip)
    push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE}))

    # 遠端只能有審過的那一版：偷插進來的 commit 留在本機，下次推送再掃描
    remote_note = git(data_repo, "show", f"origin/main:{SECRET_NOTE}")
    assert _token_line().strip() not in remote_note
    assert safety.carries_unreviewed_secret(_token_line().encode(), safety.reviewed_keys(data_repo))
    assert safety.carries_unreviewed_secret(_token_line().encode(), safety.reviewed_keys(data_repo))


def test_pushing_an_existing_reviewed_commit_remembers_its_lines(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import safety

    tracked_memory(data_repo)
    _write_secret_note(data_repo, CJS)
    git(data_repo, "add", "memory")
    git(data_repo, "commit", "-qm", "already committed")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 0

    assert not safety.carries_unreviewed_secret(CJS.encode(), safety.reviewed_keys(data_repo))


def test_a_blank_line_does_not_hide_a_deeper_continuation() -> None:
    """Fourth review 1.0.181: a blank line between the key and the indented value."""
    from ai_config import safety

    reviewed = safety.reviewed_keys_of([b"password: !!str |\n"])
    assert safety.carries_unreviewed_secret(b"password: !!str |\n\n  Fixture9Real\n", reviewed)


def test_a_comment_does_not_hide_a_deeper_continuation() -> None:
    """Fifth review 1.0.181: a comment line between the key and the indented value."""
    from ai_config import safety

    reviewed = safety.reviewed_keys_of([b"password: !!str\n"])
    assert safety.carries_unreviewed_secret(b"password: !!str\n# comment\n  Fixture9Real\n", reviewed)


def test_a_commit_landing_between_commit_and_check_is_not_pushed(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fifth review 1.0.181: a secret commit before HEAD was read, a fixing one before its tree was."""
    from ai_config import push_publish

    tracked_memory(data_repo)
    (data_repo / "memory/note.md").write_text("clean\n", encoding="utf-8")
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    real = push_publish._run_repo_git
    state = {"committed": False, "step": 0}
    other = data_repo / "memory/other.md"

    def writer(*args, **kwargs):
        if args[:1] == ("commit",):
            reply = real(*args, **kwargs)
            state["committed"] = True
            return reply
        if state["committed"] and args[:1] == ("rev-parse",) and state["step"] < 2:
            state["step"] += 1
            if state["step"] == 1:  # 讀 SHA 之前:另一個寫入者提交假密碼
                other.write_text(_token_line(), encoding="utf-8")
                git(data_repo, "add", "memory/other.md")
                git(data_repo, "commit", "-qm", "secret")
                return real(*args, **kwargs)
            # 讀樹之前：再提交一個把它刪掉的 commit,讓樹看起來跟審過的一樣
            git(data_repo, "rm", "-q", "memory/other.md")
            git(data_repo, "commit", "-qm", "fix")
        return real(*args, **kwargs)

    monkeypatch.setattr(push_publish, "_run_repo_git", writer)
    push.do_push("memory")

    remote = subprocess.run(
        ["git", "-C", str(data_repo), "log", "--format=%s", "origin/main"],
        capture_output=True, text=True, check=False,
    ).stdout
    assert "secret" not in remote.split()


@pytest.mark.parametrize(("first", "continuation"), [
    ("password: !!str |\n", "  #Fixture9\n"),
    ('password = """demo\n', 'Fixture9"""\n'),
])
def test_reviewed_header_cannot_exempt_multiline_password(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch, first: str, continuation: str,
) -> None:
    tracked_memory(data_repo)
    _write_secret_note(data_repo, first)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)
    assert push.do_push("memory", allowed_secret_paths=frozenset({SECRET_NOTE})) == 0

    _quote(data_repo, first + continuation)
    push.do_push("memory")
    assert QUOTING_NOTE not in _pushed(data_repo)


def test_unreviewed_history_during_confirmation_stays_local(
    data_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = tracked_memory(data_repo) / "MEMORY.md"
    original = index.read_bytes()
    before = git(data_repo, "rev-parse", "origin/main")
    _quote(data_repo, "clean\n")

    def confirm(prompt: str) -> bool:
        # An independent writer restores the original tree, but its history still has the token.
        for content in (_token_line().encode(), original):
            index.write_bytes(content)
            git(data_repo, "commit", "-qm", "other writer", "--only", "memory/MEMORY.md")
        return True

    patch_push(monkeypatch, "confirm_prompt", confirm)
    result = push.do_push("memory")
    assert git(data_repo, "rev-parse", "origin/main") == before
    assert result != 0
    assert git(data_repo, "rev-list", "--count", "origin/main..HEAD") == "2"
