"""remember on Codex and Antigravity: detected, installed and removed by acg."""

import json
import re
import shutil
import tarfile
from pathlib import Path

import pytest

from ai_config import locking, memory_journal, remember_snapshot
from ai_config import remember_hosts as hosts


@pytest.fixture
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    codex = tmp_path / ".codex"
    codex.mkdir()
    monkeypatch.setattr(hosts, "HOME", tmp_path)
    monkeypatch.setattr(hosts, "CODEX_HOME", codex)
    monkeypatch.setattr(locking, "BACKUP_BASE", tmp_path / "locks")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(hosts, "AGY_HOOKS", tmp_path / ".gemini" / "config" / "hooks.json")
    cache = tmp_path / "claude-cache" / "remember"
    monkeypatch.setattr(memory_journal, "REMEMBER_PLUGIN_CACHE", cache)
    # CI 上沒有 codex / agy 指令;測試談的是 acg 的行為,不是那台有什麼
    monkeypatch.setattr(hosts, "available", lambda host: True)
    for version in ("0.9.0", "0.32.0", "0.10.0"):
        scripts = cache / version / "scripts"
        scripts.mkdir(parents=True)
        for name in hosts._AGY_EVENT_SCRIPTS.values():
            (scripts / name).write_text("#!/bin/bash\n")
    return tmp_path


def _codex_config(tmp_path: Path, text: str) -> None:
    (tmp_path / ".codex" / "config.toml").write_text(text, encoding="utf-8")


def _codex_cache(tmp_path: Path, version: str) -> None:
    (tmp_path / ".codex" / "plugins" / "cache" / "remember-dev" / "remember" / version).mkdir(parents=True)


_PLUGIN_SECTION = '[plugins."remember@remember-dev"]'
_MARKET_SECTION = "[marketplaces.remember-dev]"
_TRUST_SECTION = (
    '[hooks.state."remember@remember-dev:hooks/hooks.codex.json:session_start:0:0"]\n'
    'trusted_hash = "sha256:old"\ntrusted_content_hash = "sha256:original"\n'
)


def _replace_section(path: Path, header: str, values: str = "") -> None:
    previous = path.read_text(encoding="utf-8") if path.exists() else ""
    previous = re.sub(rf"(?m)^{re.escape(header)}\n(?:[^\[][^\n]*\n|\n)*", "", previous)
    if values:
        previous += f"\n{header}\n{values}"
    path.write_text(previous, encoding="utf-8")


@pytest.fixture
def fake_snapshot_git(homes: Path, monkeypatch: pytest.MonkeyPatch):
    source = homes / "upstream"
    (source / ".agents" / "plugins").mkdir(parents=True)
    (source / ".codex-plugin").mkdir()
    (source / ".agents" / "plugins" / "marketplace.json").write_text(
        json.dumps({
            "name": "remember-dev",
            "plugins": [{"name": "remember", "source": {"source": "local", "path": "./"}}],
        }),
        encoding="utf-8",
    )
    script = source / "hook.sh"
    script.write_text("#!/bin/bash\n", encoding="utf-8")
    manifest = source / ".codex-plugin" / "plugin.json"
    manifest.write_text('{"name": "remember", "version": "0.47.0"}', encoding="utf-8")
    calls = []

    def git(*args):
        calls.append(args)
        if "archive" in args:
            with tarfile.open(args[args.index("--output") + 1], "w") as archive:
                for entry in source.iterdir():
                    archive.add(entry, arcname=entry.name)

    monkeypatch.setattr(remember_snapshot, "_git", git)
    return source, calls


@pytest.fixture
def fake_codex(homes: Path, monkeypatch: pytest.MonkeyPatch):
    calls = []
    monkeypatch.setattr(
        hosts, "_codex_plugin_commands", lambda: frozenset({"add", "list", "marketplace", "remove"}),
    )

    def run(*args, home=None):
        home = home or homes / ".codex"
        calls.append((home, args))
        path = (home / "config.toml").resolve()
        if args[:2] == ("marketplace", "add"):
            source, *_ = args[2:]
            source_type = "local" if Path(source).is_absolute() else "git"
            _replace_section(path, _MARKET_SECTION, f"source_type = {json.dumps(source_type)}\n"
                             f"source = {json.dumps(source)}\n")
        elif args[:2] == ("marketplace", "remove"):
            _replace_section(path, _MARKET_SECTION)
        elif args[0] in {"add", "install"}:
            source = Path(hosts.codex_config(home)["marketplaces"]["remember-dev"]["source"])
            manifest = json.loads((source / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
            cache = home / "plugins" / "cache" / "remember-dev" / "remember" / manifest["version"]
            assert not cache.parent.exists()
            shutil.copytree(source, cache)
            migrated = cache / ".codex-plugin" / "migrated-command-skills"
            migrated.mkdir()
            (migrated / "generated.md").write_text("migrated", encoding="utf-8")
            _replace_section(path, _PLUGIN_SECTION, "enabled = true\n")
        else:
            pytest.fail(f"Unexpected codex command: {args}")

    monkeypatch.setattr(hosts, "_run_codex", run)
    return calls


def test_newest_version_wins_numerically(homes: Path) -> None:
    assert hosts.claude_plugin_root().name == "0.32.0"


def test_codex_absent_until_config_and_cache_agree(homes: Path) -> None:
    assert hosts.codex_state() == hosts.HostState(installed=False)
    _codex_config(homes, '[plugins."remember@remember-dev"]\nenabled = true\n')
    assert hosts.codex_state().installed is False
    assert "快取" in hosts.codex_state().detail
    _codex_cache(homes, "0.33.0")
    state = hosts.codex_state()
    assert (state.installed, state.version, state.trusted) == (True, "0.33.0", False)


def test_codex_trust_is_read_from_the_hook_state(homes: Path) -> None:
    _codex_cache(homes, "0.33.0")
    _codex_config(homes, (
        '[plugins."remember@remember-dev"]\nenabled = true\n'
        '[hooks.state]\n'
        '[hooks.state."remember@remember-dev:hooks/hooks.codex.json:session_start:0:0"]\n'
        'trusted_hash = "sha256:abc"\n'
    ))
    assert hosts.codex_state().trusted is True


def test_codex_install_adds_marketplace_once_and_says_trust(
    homes: Path, fake_snapshot_git, fake_codex, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, git = fake_snapshot_git
    home = homes / ".codex"
    lines = hosts.install_codex()
    market = hosts.codex_config(home)["marketplaces"]["remember-dev"]
    cache = hosts.codex_plugin_dir(home)
    assert cache is not None
    assert [call[0] for call in fake_codex] == [home, home]
    assert [call[1] for call in fake_codex] == [
        ("marketplace", "add", market["source"]),
        ("add", "remember@remember-dev"),
    ]
    assert market["source_type"] == "local"
    assert git[-1][-1] == remember_snapshot.COMMIT
    assert any("/hooks" in line for line in lines)
    assert hosts.install_codex() == [hosts.CODEX_REVIEW_HINT]
    assert hosts.install_codex(installed_only=True) == []
    assert len(git) == 3 and len(fake_codex) == 2

    monkeypatch.setattr(remember_snapshot, "COMMIT", "1" * 40)
    assert hosts.install_codex(installed_only=True) == []
    assert len(git) == 6 and len(fake_codex) == 2  # Different commit, same tree.

    (source / "hook.sh").write_text("#!/bin/bash\n# Updated\n", encoding="utf-8")
    monkeypatch.setattr(remember_snapshot, "COMMIT", "2" * 40)
    assert hosts.CODEX_REVIEW_HINT in hosts.install_codex(installed_only=True)
    assert len(git) == 9 and len(fake_codex) == 5
    assert (cache / "hook.sh").read_text(encoding="utf-8") == "#!/bin/bash\n# Updated\n"


def test_codex_migrates_shared_plugin_and_config_once(
    homes: Path, fake_snapshot_git, fake_codex,
) -> None:
    home = homes / ".codex"
    _codex_config(homes, f'{_MARKET_SECTION}\nsource_type = "git"\n'
                  f'source = {json.dumps(hosts.CODEX_MARKETPLACE_REPO)}\n'
                  f"{_PLUGIN_SECTION}\nenabled = true\n{_TRUST_SECTION}")
    _codex_cache(homes, "0.46.0")
    old_cache = hosts.codex_plugin_dir(home)
    assert old_cache is not None
    (old_cache / ".git").mkdir()
    (old_cache / "untracked").write_text("untracked", encoding="utf-8")
    aliases = [homes / ".codex-csl", homes / ".codex-set"]
    for alias in aliases:
        alias.mkdir()
        try:
            (alias / "plugins").symlink_to(home / "plugins", target_is_directory=True)
            (alias / "config.toml").symlink_to(home / "config.toml")
        except OSError:
            pytest.skip("This machine cannot create test symlinks")
    trust = hosts.codex_config(home)["hooks"]

    lines = hosts.install_codex(installed_only=True)

    assert hosts.CODEX_REVIEW_HINT in lines
    assert {call[0] for call in fake_codex} == {home}
    assert [args[0] for _, args in fake_codex].count("add") == 1
    assert len(fake_codex) == 3
    assert not old_cache.exists()
    cache = hosts.codex_plugin_dir()
    assert cache and cache.name == "0.47.0"
    assert not (cache / ".git").exists() and not (cache / "untracked").exists()
    assert all((alias / "config.toml").is_symlink() and (alias / "plugins").is_symlink() for alias in aliases)
    assert all(hosts.codex_config(alias)["hooks"] == trust for alias in aliases)
    assert hosts.install_codex(installed_only=True) == []


def test_codex_refresh_leaves_a_disabled_plugin_alone(
    homes: Path, fake_snapshot_git, fake_codex,
) -> None:
    _codex_config(homes, f"{_PLUGIN_SECTION}\nenabled = false\n")
    assert hosts.install_codex(installed_only=True) == []
    assert fake_codex == []
    assert fake_snapshot_git[1] == []


def test_codex_refresh_removes_a_competing_cached_version(
    homes: Path, fake_snapshot_git, fake_codex,
) -> None:
    hosts.install_codex()
    _codex_cache(homes, "0.48.0")
    fake_codex.clear()

    assert hosts.CODEX_REVIEW_HINT in hosts.install_codex(installed_only=True)
    assert fake_codex == [(homes / ".codex", ("add", "remember@remember-dev"))]
    cache = hosts.codex_plugin_dir()
    assert cache and cache.name == "0.47.0"
    assert not (cache.parent / "0.48.0").exists()


def test_codex_cache_and_marketplace_are_restored_after_install_failure(
    homes: Path, fake_snapshot_git, fake_codex, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _codex_config(homes, f'{_MARKET_SECTION}\nsource_type = "git"\n'
                  f'source = {json.dumps(hosts.CODEX_MARKETPLACE_REPO)}\n'
                  f"{_PLUGIN_SECTION}\nenabled = true\n{_TRUST_SECTION}")
    _codex_cache(homes, "0.47.0")
    cache = hosts.codex_plugin_dir()
    assert cache is not None
    (cache / "old").write_text("old cache", encoding="utf-8")
    before = hosts.codex_config()
    run = hosts._run_codex

    def fail(*args, **kwargs):
        if args[0] == "add":
            cache.mkdir(parents=True)
            (cache / "partial").write_text("partial copy", encoding="utf-8")
            raise RuntimeError("plugin add failed")
        run(*args, **kwargs)

    monkeypatch.setattr(hosts, "_run_codex", fail)
    with pytest.raises(RuntimeError, match="plugin add failed"):
        hosts.install_codex(installed_only=True)
    assert hosts.codex_config() == before
    assert (cache / "old").read_text(encoding="utf-8") == "old cache"
    assert not (cache / "partial").exists()


def test_codex_never_takes_over_other_marketplace_sources(
    homes: Path, fake_snapshot_git, fake_codex,
) -> None:
    _codex_config(homes, f'{_MARKET_SECTION}\nsource_type = "local"\nsource = "other"\n'
                  f"{_PLUGIN_SECTION}\nenabled = true\n")
    before = hosts.codex_config()
    with pytest.raises(RuntimeError, match="marketplace 使用其他來源"):
        hosts.install_codex()
    assert not fake_codex and not fake_snapshot_git[1]
    assert hosts.codex_config() == before


@pytest.mark.parametrize("name", ["../escape", "/absolute", ".git/config", "scripts/a:stream", "scripts/NUL.txt"])
def test_snapshot_rejects_unsafe_archive_members(homes: Path, name: str) -> None:
    archive = homes / "archive.tar"
    with tarfile.open(archive, "w") as stream:
        stream.addfile(tarfile.TarInfo(name))
    target = homes / "snapshot"
    target.mkdir()
    with pytest.raises(RuntimeError, match="不安全的路徑"):
        remember_snapshot._extract(archive, target)
    assert list(target.iterdir()) == []


def test_codex_remove_drops_plugin_then_marketplace(
    homes: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _codex_cache(homes, "0.33.0")
    _codex_config(
        homes,
        '[marketplaces.remember-dev]\nsource = "x"\n[plugins."remember@remember-dev"]\nenabled = true\n',
    )
    calls = []
    monkeypatch.setattr(hosts, "_codex_plugin_commands", lambda: frozenset({"remove"}))
    monkeypatch.setattr(hosts, "_run_codex", lambda *a: calls.append(a))
    hosts.remove_codex()
    assert calls == [("remove", "remember@remember-dev"), ("marketplace", "remove", "remember-dev")]


def test_missing_codex_binary_is_a_clear_error(homes: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hosts.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="找不到 codex"):
        hosts.install_codex()


def test_agy_install_keeps_other_plugins_and_remove_leaves_them(homes: Path) -> None:
    hosts.AGY_HOOKS.parent.mkdir(parents=True)
    hosts.AGY_HOOKS.write_text(json.dumps({"other": {"enabled": True, "Stop": []}}))
    assert hosts.agy_state().installed is False

    assert hosts.install_agy()
    data = json.loads(hosts.AGY_HOOKS.read_text())
    assert set(data) == {"other", "remember"}
    assert data["remember"]["enabled"] is True
    assert set(data["remember"]) == {"enabled", *hosts._AGY_EVENT_SCRIPTS}
    command = data["remember"]["SessionStart"][0]["command"]
    assert command.startswith("bash ") and "0.32.0/scripts/agy-session-start-hook.sh" in command
    assert hosts.agy_state() == hosts.HostState(installed=True, version="0.32.0")
    assert hosts.install_agy() == []  # 已經一樣就不重寫

    assert hosts.remove_agy()
    assert json.loads(hosts.AGY_HOOKS.read_text()) == {"other": {"enabled": True, "Stop": []}}
    assert hosts.remove_agy() == []


def test_agy_entry_points_at_missing_scripts_is_reported(homes: Path) -> None:
    hosts.install_agy()
    for script in (memory_journal.REMEMBER_PLUGIN_CACHE / "0.32.0" / "scripts").iterdir():
        script.unlink()
    state = hosts.agy_state()
    assert state.installed is True and "腳本不存在" in state.detail


def test_agy_without_claude_remember_cannot_install(homes: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_journal, "REMEMBER_PLUGIN_CACHE", homes / "nowhere")
    with pytest.raises(RuntimeError, match="沒有 remember plugin"):
        hosts.install_agy()


def test_corrupt_agy_hooks_file_is_never_overwritten(homes: Path) -> None:
    hosts.AGY_HOOKS.parent.mkdir(parents=True)
    hosts.AGY_HOOKS.write_text("[1, 2]")
    assert "不是物件" in hosts.agy_state().detail
    with pytest.raises(RuntimeError):
        hosts.install_agy()
    assert hosts.AGY_HOOKS.read_text() == "[1, 2]"


def test_status_reports_each_host(homes: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from ai_config.commands import memory_lifecycle

    _codex_cache(homes, "0.33.0")
    _codex_config(homes, '[plugins."remember@remember-dev"]\nenabled = true\n')
    memory_lifecycle._report_hosts()
    out = capsys.readouterr().out
    assert "Codex 已裝 remember 0.33.0" in out and "/hooks" in out
    assert "Antigravity 尚未裝 remember" in out


def test_enable_and_disable_one_host_through_the_cli(homes: Path) -> None:
    from ai_config.commands import memory as command

    assert command.run_memory(["enable", "agy"]) == 0
    assert hosts.agy_state().installed is True
    assert command.run_memory(["disable", "agy"]) == 0
    assert hosts.agy_state().installed is False


def test_hosts_without_the_cli_are_neither_reported_nor_offered(
    homes: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config.commands import memory as command
    from ai_config.commands import memory_lifecycle

    monkeypatch.setattr(hosts, "available", lambda host: host != "agy")
    memory_lifecycle._report_hosts()
    out = capsys.readouterr().out
    assert "Codex" in out and "Antigravity" not in out
    assert command.run_memory(["enable", "agy"]) == 1
    assert hosts.agy_state().installed is False


def test_old_codex_without_plugins_is_explained(homes: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hosts, "_codex_plugin_commands", frozenset)
    monkeypatch.setattr(hosts, "codex_version", lambda: "codex-cli 0.77.0")
    monkeypatch.setattr(hosts, "_codex_from_npm", lambda: False)
    with pytest.raises(RuntimeError, match=r"0.77.0.*升級 Codex"):
        hosts.install_codex()


def test_a_codex_that_still_says_install_gets_install(
    homes: Path, fake_snapshot_git, fake_codex, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Windows machine one Codex release behind refused `plugin add`."""
    monkeypatch.setattr(hosts, "_codex_plugin_commands", lambda: frozenset({"install", "marketplace", "uninstall"}))

    hosts.install_codex()

    assert (homes / ".codex", ("install", "remember@remember-dev")) in fake_codex


def test_plugin_verbs_are_read_from_the_help() -> None:
    text = (
        "Manage Codex plugins\n\nUsage: codex plugin [OPTIONS] <COMMAND>\n\nCommands:\n"
        "  add          Install a plugin\n  marketplace  Manage\n  remove       Uninstall\n"
        "  help         Print this message\n\nOptions:\n  -c, --config <key=value>\n"
    )

    assert hosts._help_commands(text) == frozenset({"add", "marketplace", "remove", "help"})


def test_a_failure_says_why_not_just_the_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.setattr(hosts.shutil, "which", lambda name: "/bin/codex")
    monkeypatch.setattr(hosts.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 2, "", "error: unrecognized subcommand 'add'\n\nUsage: codex plugin [OPTIONS] <COMMAND>\n\n"
        "For more information, try '--help'.\n",
    ))

    with pytest.raises(RuntimeError, match="unrecognized subcommand 'add'"):
        hosts._run_codex("add", "remember@remember-dev")


def test_a_codex_whose_plugin_only_manages_marketplaces_is_stopped_first(
    homes: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex 0.125 (npm, on a Windows machine): `plugin` had only `marketplace`.

    acg added the marketplace and then failed on the install, leaving half a setup.
    """
    calls = []
    monkeypatch.setattr(hosts, "_codex_plugin_commands", lambda: frozenset({"marketplace", "help"}))
    monkeypatch.setattr(hosts, "codex_version", lambda: "codex-cli 0.125.0")
    monkeypatch.setattr(hosts, "_codex_from_npm", lambda: True)
    monkeypatch.setattr(hosts, "_run_codex", lambda *args: calls.append(args))

    with pytest.raises(RuntimeError, match=r"0.125.0.*升級 Codex.*npm"):
        hosts.install_codex()
    assert calls == []
