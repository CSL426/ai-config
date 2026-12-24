"""Several Antigravity accounts on one machine: shared everything, separate sign-ins."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pane_fake
import pytest

from ai_config import (
    AGY_ACCOUNT_MARKER,
    agent_helpers,
    agents_restart,
    agy_accounts,
    config,
    handoff_restart,
    helper_watch,
    keepalive_runner,
    keepalive_settings,
    pane_agents,
    pane_driver,
    paths,
    shell_block,
)

REPO = Path(__file__).resolve().parent.parent
CONVERSATION = "9cf61285-437e-4efa-8c5c-54df7f2c57b2"
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX shell and /proc")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    cli = home / ".gemini" / "antigravity-cli"
    (cli / "conversations").mkdir(parents=True)
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "antigravity").mkdir()
    (home / ".gitconfig").write_text("[user]\n", encoding="utf-8")
    (cli / "settings.json").write_text("{}", encoding="utf-8")
    # 兩個版本用過的登入檔名稱都要當成帳號自己的
    (cli / "antigravity-oauth-token").write_text("first", encoding="utf-8")
    (cli / "antigravity-oauth-token-unified").write_text("first", encoding="utf-8")
    monkeypatch.setattr(paths, "HOME", home)
    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setattr(agy_accounts, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(agy_accounts, "_binary_mark", lambda: "agy 1")
    monkeypatch.setattr(agy_accounts, "usage", lambda home, **_: (False, "還沒登入"))
    return home


@pytest.fixture
def two(home: Path) -> Path:
    try:
        agy_accounts.setup("csl", ["set"], "set")
    except OSError as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")
    return home


def test_an_added_account_shares_everything_but_the_sign_in(two: Path) -> None:
    added = two / ".agy-set"
    cli = added / ".gemini" / "antigravity-cli"

    for shared in (".gitconfig", ".config/gh", ".gemini/antigravity-cli/settings.json",
                   ".gemini/antigravity-cli/conversations"):
        assert (added / shared).is_symlink() and (added / shared).samefile(two / shared), shared
    for own in ("antigravity-oauth-token", "antigravity-oauth-token-unified"):
        assert not os.path.lexists(cli / own), own
    assert not os.path.lexists(added / ".config" / "antigravity")
    assert not os.path.lexists(added / ".agy-set")
    assert [(a.name, a.home, a.default) for a in agy_accounts.accounts()] == [
        ("csl", two, False), ("set", added, True),
    ]


def test_preparing_again_never_touches_an_accounts_own_sign_in(two: Path) -> None:
    cli = two / ".agy-set" / ".gemini" / "antigravity-cli"
    (cli / "antigravity-oauth-token-unified").write_text("second", encoding="utf-8")
    (two / ".newtool").mkdir()

    assert agy_accounts.prepare(agy_accounts.find("set")) == []

    assert (cli / "antigravity-oauth-token-unified").read_text(encoding="utf-8") == "second"
    assert (two / ".agy-set" / ".newtool").is_symlink()   # 之後才裝的工具也看得到


def test_settings_that_stopped_being_shared_are_kept_and_reported(two: Path) -> None:
    link = two / ".agy-set" / ".gemini" / "antigravity-cli" / "settings.json"
    link.unlink()
    link.write_text('{"mine": 1}', encoding="utf-8")

    notes = agy_accounts.prepare(agy_accounts.find("set"))

    assert link.is_symlink() and len(notes) == 1 and "已重新接回" in notes[0]
    kept = list(link.parent.glob("settings.json.own-*"))
    assert [path.read_text(encoding="utf-8") for path in kept] == ['{"mine": 1}']


def test_a_machine_wide_sign_in_is_refused_and_nothing_is_set_up(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows 2026-12-24: an empty home was signed in, from the one entry in Credential Manager."""
    monkeypatch.setattr(agy_accounts, "usage", lambda home, **_: (True, "Weekly Limit Remaining 80%"))

    with pytest.raises(agy_accounts.AccountError, match="共用"):
        agy_accounts.setup("csl", ["set"])

    assert agy_accounts.accounts() == [] and not (home / ".agy-set").exists()


def test_a_new_agy_is_tried_again_before_an_added_account_starts(
    two: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(agy_accounts, "usage", lambda home, **_: (True, "Weekly Limit Remaining 80%"))
    assert agy_accounts.run_prepare(["set"]) == 0          # 同一版試過了,不用每次都問

    monkeypatch.setattr(agy_accounts, "_binary_mark", lambda: "agy 2")
    assert agy_accounts.run_prepare(["set"]) == 1
    captured = capsys.readouterr()
    assert "沒有啟動" in captured.err and captured.out == ""


@pytest.mark.parametrize(("original", "added", "default"), [
    ("csl", [], ""), ("csl", ["csl"], ""), ("csl", ["usage"], ""), ("csl", ["../x"], ""),
    ("CSL", ["set"], ""), ("csl", ["set"], "other"),
])
def test_names_that_cannot_work_are_refused(home: Path, original: str, added: list, default: str) -> None:
    with pytest.raises(agy_accounts.AccountError):
        agy_accounts.setup(original, added, default)
    assert agy_accounts.accounts() == []


@pytest.mark.parametrize("raw", [
    "x", {"original": "csl"}, {"original": "csl", "added": ["set"], "default": "gone"},
    {"original": "csl", "added": ["../../etc"], "default": "csl"}, {"original": 1, "added": ["set"], "default": 1},
])
def test_a_damaged_setting_means_one_account(home: Path, raw: object) -> None:
    config.save_value(agy_accounts.CONFIG_KEY, raw)
    assert agy_accounts.accounts() == []


def test_the_names_do_not_disturb_the_rest_of_the_configuration(home: Path, tmp_path: Path) -> None:
    target = tmp_path / "config.json"
    target.write_text(json.dumps({"data_repo": "/d", "memory_note_size_warn_kb": 9}), encoding="utf-8")
    config.save_value(agy_accounts.CONFIG_KEY, {"a": 1})
    config.save_value(agy_accounts.CONFIG_KEY, None)
    assert json.loads(target.read_text(encoding="utf-8")) == {"data_repo": "/d", "memory_note_size_warn_kb": 9}

    target.write_text("{broken", encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.save_value(agy_accounts.CONFIG_KEY, None)
    assert target.read_text(encoding="utf-8") == "{broken"


@posix_only
@pytest.mark.parametrize(("typed", "account", "arguments"), [
    ("agy", "set", ""), ("agy csl usage", "csl", "usage"), ("agy set -p 'a b'", "set", "-p|a b"),
    ("agy usage", "set", "usage"),
])
def test_the_shell_function_picks_the_account(
    two: Path, tmp_path: Path, typed: str, account: str, arguments: str,
) -> None:
    binaries = tmp_path / "bin"
    binaries.mkdir()
    (binaries / "acg").write_text("#!/bin/sh\necho \"prepare $2\"\n", encoding="utf-8")
    (binaries / "agy").write_text(
        '#!/bin/sh\necho "home $HOME ssh ${SSH_CONNECTION:-none}"\nIFS="|"; echo "args $*"\n', encoding="utf-8")
    for tool in ("acg", "agy"):
        (binaries / tool).chmod(0o755)
    env = {"PATH": f"{binaries}:/usr/bin:/bin", "HOME": "/somewhere/else"}

    done = subprocess.run(
        ["bash", "-c", f"{agy_accounts.block()}\n{typed}"], env=env, capture_output=True, text=True, check=True,
        encoding="utf-8",
    ).stdout.splitlines()

    if account == "csl":
        assert done == [f"home {two} ssh none", f"args {arguments}"]
    else:
        expected = "|".join(part for part in ("--no-server", arguments) if part)
        assert done == [
            "prepare set", f"home {two / '.agy-set'} ssh 127.0.0.1 0 127.0.0.1 22", f"args {expected}",
        ]


@posix_only
def test_agy_does_not_start_when_the_account_could_not_be_prepared(two: Path, tmp_path: Path) -> None:
    (tmp_path / "acg").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (tmp_path / "agy").write_text("#!/bin/sh\necho started\n", encoding="utf-8")
    for tool in ("acg", "agy"):
        (tmp_path / tool).chmod(0o755)
    done = subprocess.run(
        ["bash", "-c", f"{agy_accounts.block()}\nagy set"], env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert done.returncode == 1 and done.stdout == ""


@pytest.mark.skipif(shutil.which("pwsh") is None and os.name != "nt", reason="needs PowerShell")
def test_the_powershell_function_restores_the_environment(two: Path, tmp_path: Path) -> None:
    script = tmp_path / "try.ps1"
    # 用 cmd 內建的指令代替 agy.exe,印出它看到的環境
    body = agy_accounts._powershell_block().replace(
        "(Get-Command agy -CommandType Application | Select-Object -First 1).Source", "'Show-Env'",
    ).replace(f"'{paths.standalone_install_path()}'", "'Set-Ok'")
    assert "Show-Env" in body and "Set-Ok" in body
    script.write_text(
        "function Show-Env { \"$env:HOME|$env:SSH_CONNECTION|$($args -join ',')\" }\n"
        "function Set-Ok { $global:LASTEXITCODE = 0 }\n"
        f"$env:HOME = 'before'; $env:SSH_CONNECTION = $null\n{body}\nagy usage\nagy csl usage\n"
        "\"$env:HOME|$env:SSH_CONNECTION\"\n", encoding="utf-8-sig")
    shell = shutil.which("pwsh") or "powershell"
    done = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
    )
    assert done.stdout.split() and done.stdout.splitlines() == [
        f"{two / '.agy-set'}|127.0.0.1 0 127.0.0.1 22|--no-server,usage", "before||usage", "before|",
    ], done.stderr


def test_the_powershell_function_runs_the_program_the_installer_puts_there(two: Path) -> None:
    """2026-12-24: it named acg.exe, which only ever is acg.cmd, so a plain `agy` failed in PowerShell."""
    called = [line.split("'")[1] for line in agy_accounts._powershell_block().splitlines() if "__agy-prepare" in line]
    assert called == [str(paths.standalone_install_path())]
    installer = (REPO / "install.ps1").read_text(encoding="utf-8")
    assert re.search(r"Join-Path \$BinDir '?ai-config\.exe", installer)


def test_setup_and_remove_leave_the_rest_of_the_startup_file(home: Path) -> None:
    rc = shell_block.posix_rc()
    rc.write_text("alias ll='ls -l'\n", encoding="utf-8")
    try:
        agy_accounts.setup("csl", ["set"])
    except OSError as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")
    text = rc.read_text(encoding="utf-8")
    assert text.startswith("alias ll='ls -l'\n") and "local account=csl" in text
    assert agy_accounts.refresh() == []

    agy_accounts.remove()

    assert rc.read_text(encoding="utf-8") == "alias ll='ls -l'\n"
    assert agy_accounts.accounts() == [] and (home / ".agy-set").is_dir()


@posix_only
def test_acg_started_by_an_added_account_sees_the_real_home(two: Path) -> None:
    code = "from ai_config import paths; import os; print(paths.HOME, os.environ['HOME'])"
    env = {**os.environ, "HOME": str(two / ".agy-set"), "PYTHONPATH": str(REPO)}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True,
                          encoding="utf-8")
    assert done.stdout.split() == [str(two), str(two)]

    # 標記指到別的地方就不理它
    stranger = two.parent / "stranger"
    stranger.mkdir()
    (stranger / AGY_ACCOUNT_MARKER).write_text(f"{two}\n", encoding="utf-8")
    done = subprocess.run([sys.executable, "-c", code], env={**env, "HOME": str(stranger)}, capture_output=True,
                          text=True, check=True, encoding="utf-8")
    assert done.stdout.split() == [str(stranger), str(stranger)]


# ─── what an independent review reproduced (2026-12-24) ───────


@pytest.mark.parametrize("folder", ["", ".gemini", ".gemini/antigravity-cli", ".config"])
def test_an_account_folder_that_is_a_link_is_never_used(two: Path, folder: str) -> None:
    """Linked back, the two accounts would hold one and the same sign-in file."""
    own = two / ".agy-set" / folder
    shutil.move(own, two.parent / "moved")
    own.symlink_to(two / folder, target_is_directory=True)
    settings = two / ".gemini" / "antigravity-cli" / "settings.json"

    with pytest.raises(agy_accounts.AccountError, match="是連結"):
        agy_accounts.ensure(str(two / ".agy-set"))

    assert not settings.is_symlink() and settings.read_text(encoding="utf-8") == "{}"


def test_a_kept_copy_never_replaces_an_earlier_one(two: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Noon(agy_accounts.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1)

    monkeypatch.setattr(agy_accounts, "datetime", Noon)
    link = two / ".agy-set" / ".gemini" / "antigravity-cli" / "settings.json"
    for content in ("first", "second"):
        link.unlink()
        link.write_text(content, encoding="utf-8")
        agy_accounts.prepare(agy_accounts.find("set"))
    kept = sorted(path.read_text(encoding="utf-8") for path in link.parent.glob("settings.json.own-*"))
    assert kept == ["first", "second"]


def test_a_startup_file_is_never_written_through_a_link(tmp_path: Path) -> None:
    rc, private = tmp_path / ".bashrc", tmp_path / "private"
    rc.write_text("before\n", encoding="utf-8")
    private.write_text("mine", encoding="utf-8")
    try:
        for name in ("..bashrc.acg-new", ".bashrc.acg-bak"):
            (tmp_path / name).symlink_to(private)
    except OSError as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")

    assert shell_block.write(rc, "# >", "# <", "# >\nx\n# <")

    assert private.read_text(encoding="utf-8") == "mine" and not rc.is_symlink()


def test_settings_between_two_unfinished_blocks_are_not_dropped(tmp_path: Path) -> None:
    rc = tmp_path / ".bashrc"
    rc.write_text("a\n# >\nexport KEEP=1\n# >\nx\n# <\nb\n", encoding="utf-8")
    with pytest.raises(ValueError, match="少了結尾"):
        shell_block.drop(rc, "# >", "# <")
    assert "KEEP" in rc.read_text(encoding="utf-8")


@pytest.mark.parametrize("said", ["cannot check sign in: offline", ""])
def test_an_answer_agy_does_not_give_is_not_taken_for_signed_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, said: str,
) -> None:
    monkeypatch.setattr(
        agy_accounts.subprocess, "run", lambda args, **_kw: subprocess.CompletedProcess(args, 2, said, ""))
    with pytest.raises(agy_accounts.AccountError, match="看不懂"):
        agy_accounts.usage(tmp_path)


def test_a_name_never_changes_which_account_it_means(two: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(agy_accounts.AccountError, match="remove"):
        agy_accounts.setup("set", ["csl"], "csl")
    assert [account.name for account in agy_accounts.accounts()] == ["csl", "set"]

    # 舊終端機裡的函式帶著它當時的資料夾
    assert agy_accounts.run_prepare(["set", str(two / ".agy-old")]) == 1
    assert "新的終端機" in capsys.readouterr().err


def test_a_setup_or_removal_that_fails_changes_nothing(home: Path) -> None:
    rc = shell_block.posix_rc()
    rc.write_text(f"{agy_accounts.BLOCK_BEGIN}\nunfinished\n", encoding="utf-8")
    with pytest.raises(agy_accounts.AccountError, match="少了結尾"):
        agy_accounts.setup("csl", ["set"])
    assert agy_accounts.accounts() == []

    config.save_value(agy_accounts.CONFIG_KEY, {"original": "csl", "added": ["set"], "default": "csl"})
    with pytest.raises(agy_accounts.AccountError, match="少了結尾"):
        agy_accounts.remove()
    assert len(agy_accounts.accounts()) == 2


@posix_only
@pytest.mark.parametrize("env", [{}, {"HOME": "/somewhere/else"}])
def test_a_pane_of_unknown_account_is_not_exited(fake: pane_fake.FakeHerdr, env: dict) -> None:
    fake.add("w1:p2", kind="agy", real=CONVERSATION, env=env)
    outcome = agents_restart.restart_pane("w1:p2")
    assert outcome.status == "skipped" and "分不出" in outcome.detail
    assert fake.typed == []


@posix_only
def test_no_path_starts_an_added_account_that_is_not_separate(
    fake: pane_fake.FakeHerdr, two: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.add("w1:p2", kind="agy", real=CONVERSATION, env={"HOME": str(two / ".agy-set")})
    monkeypatch.setattr(agy_accounts, "_binary_mark", lambda: "agy 2")
    monkeypatch.setattr(agy_accounts, "usage", lambda home, **_: (True, "Weekly Limit Remaining 80%"))
    monkeypatch.setattr(pane_agents, "pane_stale", lambda kind, pid, **_kw: True)
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda *a: None)
    monkeypatch.setattr(helper_watch, "_closed", lambda: [
        {"kind": "agy", "session": CONVERSATION, "cwd": str(two), "env": {"HOME": str(two / ".agy-set")}}])
    monkeypatch.setattr(agent_helpers, "open_pane", lambda *a, **k: pytest.fail("must not open a pane"))

    assert agents_restart.restart_pane("w1:p2").status == "skipped"
    with pytest.raises(pane_driver.PaneError, match="沒有啟動"):
        handoff_restart.restart("w1:p2", CONVERSATION, "一條線")
    with pytest.raises(pane_driver.PaneError, match="沒有啟動"):
        helper_watch.reopen(CONVERSATION)
    assert fake.typed == []


@posix_only
def test_a_switch_that_does_not_come_up_returns_to_the_old_account(
    fake: pane_fake.FakeHerdr, two: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agy_accounts, "usage", lambda home, **_: (True, "Weekly Limit Remaining 80%"))
    pane = fake.add("w1:p2", kind="agy", real=CONVERSATION, env={"HOME": str(two)})
    fake.on_submit = lambda _pane, line: ".agy-set" in line   # 新帳號的 agy 起不來

    with pytest.raises(pane_driver.PaneError, match="已用原本的帳號接回"):
        agent_helpers.switch_account("w1:p2", account="set")

    assert pane.kind == "agy" and pane.real == CONVERSATION and pane.env["HOME"] == str(two)


# ─── panes ────────────────────────────────────────────────────


@pytest.fixture
def fake(two: Path, monkeypatch: pytest.MonkeyPatch) -> pane_fake.FakeHerdr:
    fake = pane_fake.install(monkeypatch)
    monkeypatch.setattr(
        pane_agents, "process_environ",
        lambda pid, **_kw: next((dict(p.env) for p in fake.panes.values() if p.pid == pid), {}),
    )
    return fake


def _typed_agy(fake: pane_fake.FakeHerdr, pane: str) -> list[str]:
    return [line for line in fake.typed_lines(pane) if "command agy" in line]


@posix_only
@pytest.mark.parametrize("account", ["csl", "set"])
def test_a_restarted_pane_stays_on_its_account(fake: pane_fake.FakeHerdr, two: Path, account: str) -> None:
    home = agy_accounts.find(account).home
    fake.add("w1:p2", kind="agy", real=CONVERSATION, env={"HOME": str(home)})

    outcome = agents_restart.restart_pane("w1:p2")

    assert outcome.status == "restarted", outcome.detail
    typed = _typed_agy(fake, "w1:p2")
    assert len(typed) == 1 and typed[0].startswith(f"HOME={home} ")
    assert ("--no-server" in typed[0]) == (account == "set") == ("SSH_CONNECTION=" in typed[0])
    assert typed[0].endswith(f"--conversation={CONVERSATION}")


@posix_only
def test_a_pane_moves_to_the_other_account_only_when_it_is_signed_in(
    fake: pane_fake.FakeHerdr, two: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pane = fake.add("w1:p2", kind="agy", real=CONVERSATION, env={"HOME": str(two)})
    with pytest.raises(pane_driver.PaneError, match="還沒登入"):
        agent_helpers.switch_account("w1:p2")
    assert fake.typed == []

    monkeypatch.setattr(agy_accounts, "usage", lambda home, **_: (True, "Weekly Limit Remaining 80%"))
    assert "已切換至 set" in agent_helpers.switch_account("w1:p2", account="set")
    assert pane.real == CONVERSATION and pane.env["HOME"] == str(two / ".agy-set")

    with pytest.raises(pane_driver.PaneError, match="已經是 set"):
        agent_helpers.switch_account("w1:p2", account="set")


@posix_only
def test_a_handoff_relaunch_starts_the_new_binary_on_the_same_account(
    fake: pane_fake.FakeHerdr, two: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pane_agents, "pane_stale", lambda kind, pid, **_kw: True)
    monkeypatch.setattr(handoff_restart, "_require_pending", lambda *a: None)
    fake.add("w1:p2", kind="agy", real=CONVERSATION, env={"HOME": str(two / ".agy-set")})

    handoff_restart.restart("w1:p2", CONVERSATION, "一條線")

    typed = _typed_agy(fake, "w1:p2")
    assert len(typed) == 1 and typed[0].startswith(f"HOME={two / '.agy-set'} ")
    assert typed[0].endswith("command agy --no-server")


def test_without_proc_an_agy_pane_of_unknown_account_is_left_alone(
    fake: pane_fake.FakeHerdr, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pane_agents, "_is_proc_available", lambda root: False)
    fake.add("w1:p2", kind="agy", real=CONVERSATION)
    outcome = agents_restart.restart_pane("w1:p2")
    assert outcome.status == "skipped" and "分不出這格是哪一個" in outcome.detail
    assert fake.typed == []


# ─── keepalive ────────────────────────────────────────────────


def test_keepalive_wakes_every_account_with_its_own_record(
    two: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "keepalive"
    state.mkdir()
    monkeypatch.setattr(keepalive_settings, "_state_dir", lambda: state)
    monkeypatch.setattr(keepalive_runner, "_append_log", lambda *a, **k: None)
    listed: list = []
    monkeypatch.setattr(
        keepalive_runner, "_agy_listing", lambda env=None: listed.append(env["HOME"]) or "gemini-4-neon-low\tNeon")
    calls: list = []

    def run(args, tool, label, env, cwd=None, **_kw):
        calls.append((env["HOME"], "--no-server" in args, label))
        conversation = f"c-{len(calls)}"
        return 0, subprocess.CompletedProcess(args, 0, json.dumps({"conversation_id": conversation}), "")

    monkeypatch.setattr(keepalive_runner, "_run", run)

    assert keepalive_runner._send_agy(["agy", "-p", "hi"], "agy") == 0

    added = str(two / ".agy-set")
    assert listed == [str(two), added]
    assert [(home, separate) for home, separate, _ in calls] == [(str(two), False), (added, True)]
    assert "(set)" in calls[1][2]
    records = [json.loads((state / name).read_text(encoding="utf-8"))["groups"] for name in (
        "keepalive-agy-conversation.json", "keepalive-agy-conversation-set.json")]
    assert records == [{"gemini-4": "c-1"}, {"gemini-4": "c-2"}]
