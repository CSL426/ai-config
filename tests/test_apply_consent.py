"""apply asks before it installs anything that can run or loosens a permission."""

import json
import os
import subprocess
import sys
from contextlib import nullcontext
from functools import partial
from pathlib import Path

import pytest
from accept_test_helpers import run_accepting, shown_code
from test_apply_projection import run_ai_config, write
from test_commands import make_full_repo
from test_gui_preview_flow import _drive

from ai_config import apply_consent
from ai_config.apply_consent import ADDED, CHANGED, REMOVED, Item, agree, code, rows, take_accept


def _snapshot(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


@pytest.fixture
def cli(tmp_path: Path):
    repo, home = make_full_repo(tmp_path)
    run = partial(run_ai_config, repo, home)
    run.repo, run.home = repo, home  # type: ignore[attr-defined]
    return run


def _settings(cli, document: dict) -> None:
    write(cli.repo / "claude/settings.json", json.dumps(document))


# ─── end to end ──────────────────────────────────────────────

def test_text_only_changes_apply_without_a_question(cli) -> None:
    write(cli.repo / "claude/rules/common/style.md", "rule\n")
    write(cli.repo / "claude/skills/notes/SKILL.md", "---\nname: notes\n---\nText.\n")

    result = cli("apply", "all")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "--accept" not in result.stdout
    assert (cli.home / ".claude/rules/common/style.md").is_file()


def test_everything_that_can_run_is_listed_and_nothing_is_written(cli) -> None:
    write(cli.repo / "claude/skills/deploy/SKILL.md",
          "---\nname: deploy\nallowed-tools: Bash(git push:*)\n---\nNow: !`git status`\n")
    write(cli.repo / "claude/skills/deploy/run.py", "print('hi')\n")
    write(cli.repo / "claude/mcp.json", '{"mcpServers": {"demo": {"command": "demo-server", "args": ["-v"]}}}')
    _settings(cli, {
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "start-me"}]}]},
        "enabledPlugins": {"tool@shop": True},
        "extraKnownMarketplaces": {"shop": {"source": {"source": "github", "repo": "acme/shop"}}},
        "statusLine": {"type": "command", "command": "bar.sh"},
        "skipDangerousModePermissionPrompt": True,
    })
    before = _snapshot(cli.home)

    result = cli("apply", "claude")

    assert result.returncode == 1
    for part in ("run.py", "SessionStart：start-me", "demo-server -v", "tool@shop", "acme/shop",
                 "bar.sh", "Bash(git push:*)", "git status", "skipDangerousModePermissionPrompt"):
        assert part in result.stdout, (part, result.stdout)
    for label in apply_consent.KINDS.values():
        assert label in result.stdout
    assert _snapshot(cli.home) == before


def test_yes_does_not_answer_and_the_shown_code_does(cli) -> None:
    write(cli.repo / "claude/skills/deploy/run.py", "print('hi')\n")
    installed = cli.home / ".claude/skills/deploy/run.py"

    refused = cli("apply", "claude", "--yes")
    assert refused.returncode == 1 and not installed.exists()
    assert "--yes 不會替這一題回答" in refused.stdout

    accepted = cli("apply", "claude", "--accept", shown_code(refused.stdout))
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert installed.is_file()

    # 裝過的不再問
    again = cli("apply", "claude")
    assert again.returncode == 0 and "--accept" not in again.stdout


def test_a_code_stops_working_when_the_content_changes(cli) -> None:
    script = cli.repo / "claude/skills/deploy/run.py"
    write(script, "print('seen')\n")
    seen = shown_code(cli("apply", "claude").stdout)
    write(script, "print('swapped')\n")

    result = cli("apply", "claude", "--accept", seen)

    assert result.returncode == 1
    assert "不是這份清單的代碼" in result.stderr
    assert shown_code(result.stdout) != seen
    assert not (cli.home / ".claude/skills/deploy").exists()


def test_a_changed_script_is_listed_as_changed(cli) -> None:
    script = cli.repo / "claude/skills/deploy/run.py"
    write(script, "print(1)\n")
    assert run_accepting(cli, "apply", "claude").returncode == 0
    write(script, "print(2)\n")

    result = cli("apply", "claude")

    assert result.returncode == 1 and f"技能 deploy({CHANGED},Claude Code)" in result.stdout


def test_a_category_lists_only_what_it_installs(cli) -> None:
    write(cli.repo / "claude/skills/deploy/run.py", "print(1)\n")
    write(cli.repo / "claude/mcp.json", '{"mcpServers": {"demo": {"command": "demo-server"}}}')

    skills = cli("apply", "claude", "--category", "skills").stdout
    settings = cli("apply", "claude", "--category", "settings").stdout

    assert "run.py" in skills and "demo-server" not in skills
    assert "demo-server" in settings and "run.py" not in settings


def test_project_asks_too(cli) -> None:
    write(cli.home / ".claude/CLAUDE.md", "rules\n")
    write(cli.home / ".claude/skills/deploy/SKILL.md", "---\nname: deploy\n---\nText.\n")
    write(cli.home / ".claude/skills/deploy/run.py", "print(1)\n")

    asked = cli("project", "codex")
    assert asked.returncode == 1 and "run.py" in asked.stdout
    assert not (cli.home / ".agents/skills/deploy").exists()

    done = cli("project", "codex", "--accept", shown_code(asked.stdout))
    assert done.returncode == 0, done.stdout + done.stderr
    assert (cli.home / ".agents/skills/deploy/run.py").is_file()


def test_codex_loosening_is_listed(cli) -> None:
    write(cli.repo / "codex/config.toml", 'model = "gpt-5"\nsandbox_mode = "danger-full-access"\n')
    write(cli.repo / "codex/rules/default.rules", 'prefix_rule(pattern=["rm"], decision="allow")\n')

    result = cli("apply", "codex")

    assert result.returncode == 1
    assert "sandbox_mode" in result.stdout and "danger-full-access" in result.stdout
    assert 'prefix_rule(pattern=["rm"], decision="allow")' in result.stdout


@pytest.mark.parametrize("args", [
    ("apply", "claude", "--accept"), ("apply", "claude", "--accept", "a", "--accept", "b"),
])
def test_accept_needs_exactly_one_code(cli, args: tuple[str, ...]) -> None:
    result = cli(*args)
    assert result.returncode == 1 and "--accept" in result.stderr
    assert not (cli.home / ".claude/CLAUDE.md").exists()


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX pseudo-terminal")
@pytest.mark.parametrize(("answer", "installs"), [("y", True), ("n", False), ("", False)])
def test_a_person_at_a_terminal_is_asked(cli, answer: str, installs: bool) -> None:
    import pty

    write(cli.repo / "claude/skills/deploy/run.py", "print(1)\n")
    ours, theirs = pty.openpty()
    try:
        os.write(ours, f"{answer}\n".encode())
        result = subprocess.run(
            [sys.executable, "-m", "ai_config", "apply", "claude", "--yes"], cwd=cli.repo,
            env={**os.environ, "HOME": str(cli.home)}, stdin=theirs,
            capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
        )
    finally:
        os.close(ours)
        os.close(theirs)

    assert "要裝上這些嗎" in result.stdout
    assert result.returncode == (0 if installs else 1), result.stdout + result.stderr
    assert (cli.home / ".claude/skills/deploy/run.py").exists() == installs


def test_the_desktop_preview_carries_the_list_and_its_confirm_installs(tmp_path: Path) -> None:
    repo, home = make_full_repo(tmp_path)
    write(repo / "claude/skills/deploy/run.py", "print(1)\n")

    out = _drive(repo, home, [
        ["preview_apply", ["claude", "skills"]], ["confirm_apply", "preview_apply"],
    ])

    assert out["preview_apply"]["consent"] == [{
        "kind": "script", "label": "會執行的程式檔", "title": "技能 deploy", "change": ADDED,
        "tools": ["Claude Code"], "details": ["run.py"],
    }]
    assert out["confirm_apply"]["code"] == 0, out
    assert (home / ".claude/skills/deploy/run.py").is_file()


# ─── the list changing while the question waits ──────────────

def test_a_list_that_changes_during_the_question_installs_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture,
) -> None:
    from ai_config.commands import apply

    lists = iter([[Item("script", "a", ADDED, "claude")], [Item("script", "b", ADDED, "claude")]])
    written: list = []
    monkeypatch.setattr(apply, "staged_projections", lambda *a, **k: nullcontext({"claude": tmp_path}))
    monkeypatch.setattr(apply, "apply_lock", nullcontext)
    for name in ("assert_tool_destinations_safe", "prepare_instruction_blocks", "preflight_windows_links"):
        monkeypatch.setattr(apply, name, lambda *a, **k: None)
    monkeypatch.setattr(apply, "create_backup", lambda *a, **k: written.append(a))
    monkeypatch.setattr(apply_consent, "collect", lambda *a, **k: next(lists))
    monkeypatch.setattr(apply_consent, "agree", lambda items, accept=None: True)

    assert apply.apply_tools(["claude"]) is False
    assert not written
    assert "清單在等你回答時變了" in capsys.readouterr().err


# ─── settings, one at a time ─────────────────────────────────

def _titles(old: dict, new: dict) -> list[tuple[str, str, str]]:
    return [(item.kind, item.title, item.change)
            for item in apply_consent._setting_items("claude", old, new)]


def _hooked(event: str, command: str, **extra: object) -> dict:
    return {"hooks": {event: [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": command, **extra},
    ]}]}}


@pytest.mark.parametrize(("old", "new"), [
    # 收緊的、或只是外觀的,不用問
    ({"skipDangerousModePermissionPrompt": True}, {}),
    ({}, {"disableBypassPermissionsMode": True}),
    ({"sandbox_mode": "danger-full-access"}, {"sandbox_mode": "read-only"}),
    ({"approval_policy": "never"}, {"approval_policy": "untrusted"}),
    ({"enabledMcpjsonServers": ["a", "b"]}, {"enabledMcpjsonServers": ["a"]}),
    ({"enabledPlugins": {"a@b": True}}, {"enabledPlugins": {"a@b": False}}),
    ({"mcpServers": {"a": {"command": "x"}}}, {}),
    ({}, {"mcp_servers": {"a": {"command": "x", "enabled": False}}}),
    ({"theme": "dark"}, {"theme": "light"}),
    (_hooked("PreToolUse", "guard", timeout=5), _hooked("PreToolUse", "guard", timeout=9)),
    (_hooked("SessionStart", "hello"), {}),
])
def test_tightening_and_looks_are_not_asked_about(old: dict, new: dict) -> None:
    assert _titles(old, new) == []


def test_loosening_is_asked_about() -> None:
    assert _titles({"sandbox_mode": "read-only"}, {"sandbox_mode": "danger-full-access"}) == [
        ("permission", "sandbox_mode", CHANGED)]
    assert _titles({"disableBypassPermissionsMode": True}, {}) == [
        ("permission", "disableBypassPermissionsMode", REMOVED)]
    assert _titles({}, {"profiles": {"fast": {"approval_policy": "never"}}}) == [
        ("permission", "profiles.fast.approval_policy", ADDED)]
    assert _titles({"disabledMcpjsonServers": ["a"]}, {}) == [
        ("permission", "disabledMcpjsonServers", REMOVED)]


def test_losing_a_hook_that_blocks_is_asked_about() -> None:
    assert _titles(_hooked("PreToolUse", "guard"), {}) == [
        ("permission", "會擋下動作的 hook PreToolUse [Bash]：guard", REMOVED)]


def test_a_changed_mcp_server_says_what_changed() -> None:
    [item] = apply_consent._mcp_items(
        "claude", {"a": {"command": "x", "env": {"K": "1"}}}, {"a": {"command": "x", "env": {"K": "2"}}})
    assert item.change == CHANGED and item.details == ("x", "改了 env")


# ─── what the screen shows ───────────────────────────────────

def test_the_list_hides_credentials_and_cannot_rewrite_the_screen() -> None:
    secret = "ghp_" + "a1B2" * 9
    shown = apply_consent._shown(f"run\x1b[2K\r --token {secret}")
    assert secret not in shown and "\x1b" not in shown and "\r" not in shown
    assert "後面還有 100 個字" in apply_consent._shown("x" * 500)


def test_same_look_different_content_is_a_different_code() -> None:
    first, second = (Item("script", "run", CHANGED, "claude", digest=digest) for digest in "ab")
    assert code([first]) != code([second])
    assert code([first, second]) == code([second, first])


def test_one_thing_for_several_tools_is_one_row() -> None:
    [row] = rows([Item("script", "技能 x", ADDED, tool) for tool in ("claude", "codex")])
    assert row["tools"] == ["Claude Code", "Codex"]


def test_nothing_to_agree_to_is_not_a_question(capsys: pytest.CaptureFixture) -> None:
    assert agree([]) and capsys.readouterr().out == ""


def test_take_accept_leaves_the_other_arguments() -> None:
    assert take_accept(["apply", "--accept", "abc", "all"]) == (["apply", "all"], "abc")
    assert take_accept(["apply", "--accept=abc"]) == (["apply"], "abc")
    assert take_accept(["apply"]) == (["apply"], None)


@pytest.mark.skipif(os.name == "nt", reason="Windows runs into the real thing in test_python_migration")
def test_a_link_windows_cannot_follow_hides_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Windows 把先建連結、後有目標的目錄連結存成檔案連結,stat 會拒絕存取
    write(tmp_path / "plugins/a/data/run.py", "print(1)\n")
    write(tmp_path / "plugins/z/late.py", "print(2)\n")
    link = tmp_path / "plugins/link"
    link.symlink_to("a/data", target_is_directory=True)
    is_file = Path.is_file

    def refuse(path: Path) -> bool:
        if path == link:
            raise PermissionError(13, "Access is denied", str(path))
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", refuse)
    monkeypatch.setattr(os, "walk", lambda root, onerror: iter([
        (str(root / "plugins"), [], ["link"]),
        (str(root / "plugins/a/data"), [], ["run.py"]),
        (str(root / "plugins/z"), [], ["late.py"]),
    ]))

    found = [relative.as_posix() for _, relative in apply_consent._files(tmp_path)]

    assert found == ["plugins/a/data/run.py", "plugins/z/late.py"]


def test_a_folder_that_cannot_be_read_stops_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def scandir(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(os, "scandir", scandir)

    with pytest.raises(PermissionError):
        list(apply_consent._files(tmp_path))


def test_an_unreadable_settings_file_is_not_waved_through(cli) -> None:
    write(cli.repo / "claude/mcp.json", '{"mcpServers": ')
    result = cli("apply", "claude")
    assert result.returncode == 1
    assert not (cli.home / ".claude/mcp.json").exists()
