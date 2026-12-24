"""/acg follows acg across Claude Code, Codex, and Antigravity."""

import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from ai_config import claude_plugin
from ai_config.commands import update

REPO_ROOT = Path(__file__).resolve().parents[1]


def _fake(monkeypatch: pytest.MonkeyPatch, plugins, markets, *, failing=()) -> list:
    """A claude CLI whose `plugin list --json` reports `plugins` (None = no --json)."""
    seen: list = []

    def run(argv, **kwargs):
        args = list(argv[1:])
        seen.append(args)
        if args[-1:] == ["--json"]:
            listing = markets if args[:3] == ["plugin", "marketplace", "list"] else plugins
            if listing is None:
                return subprocess.CompletedProcess(argv, 1, "", "unknown option --json")
            return subprocess.CompletedProcess(argv, 0, json.dumps(listing), "")
        code = 1 if args[1] in failing else 0
        return subprocess.CompletedProcess(argv, code, "done", "refused" if code else "")

    monkeypatch.setattr(claude_plugin.subprocess, "run", run)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: "/bin/claude")
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: None)
    monkeypatch.delenv(claude_plugin.OPT_OUT, raising=False)
    return seen


@pytest.fixture(autouse=True)
def _unreleased(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests are about install versus update; pinning has its own below."""
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: None)


def _mutations(seen: list) -> list:
    return [args for args in seen if args[-1:] != ["--json"]]


USER_ACG = [{"id": "acg@acg", "scope": "user", "version": "1.0.96"}]


def test_an_installed_plugin_is_updated(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake(monkeypatch, USER_ACG, [{"name": "acg"}])

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [["plugin", "update", "acg@acg"]]


def test_a_missing_plugin_is_installed_with_its_marketplace(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake(monkeypatch, [], [])

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [
        ["plugin", "marketplace", "add", "CSL426/ai-config"],
        ["plugin", "install", "acg@acg", "--scope", "user"],
    ]


def test_a_known_marketplace_is_not_added_again(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake(monkeypatch, [], [{"name": "acg"}])

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [["plugin", "install", "acg@acg", "--scope", "user"]]


def test_a_project_scoped_copy_does_not_count_as_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    # 某個專案裝了一份,不代表這個使用者在其他地方也有 /acg
    seen = _fake(monkeypatch, [{"id": "acg@acg", "scope": "project"}], [{"name": "acg"}])

    claude_plugin.ensure("CSL426/ai-config")

    assert ["plugin", "install", "acg@acg", "--scope", "user"] in _mutations(seen)


def test_a_claude_without_json_listing_is_only_updated(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake(monkeypatch, None, None)

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [["plugin", "update", "acg@acg"]]


def test_opting_out_touches_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake(monkeypatch, [], [])
    monkeypatch.setenv(claude_plugin.OPT_OUT, "1")

    claude_plugin.ensure("CSL426/ai-config")

    assert seen == []


def test_without_claude_there_is_nothing_to_do(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake(monkeypatch, [], [])
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: None)

    claude_plugin.ensure("CSL426/ai-config")

    assert seen == []


def test_a_refused_install_warns_and_the_update_still_succeeds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _fake(monkeypatch, [], [{"name": "acg"}], failing=("install",))
    monkeypatch.setattr(update, "_run_update", lambda version=None: 0)
    monkeypatch.setattr(update, "_refresh_after_update", lambda: None)

    assert update.run_update() == 0
    assert "沒有裝上 /acg" in capsys.readouterr().out


def test_a_successful_update_brings_the_plugin_along(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three machines sat on plugin 1.0.63 while acg itself was at 1.0.79,
    because nothing but a person remembering ever ran `claude plugin update`."""
    seen = _fake(monkeypatch, USER_ACG, [{"name": "acg"}])
    monkeypatch.setattr(update, "_run_update", lambda version=None: 0)
    monkeypatch.setattr(update, "_refresh_after_update", lambda: None)

    assert update.run_update() == 0
    assert ["plugin", "update", "acg@acg"] in seen


def test_a_failed_update_leaves_the_plugin_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake(monkeypatch, [], [])
    monkeypatch.setattr(update, "_run_update", lambda version=None: 1)

    assert update.run_update() == 1
    assert seen == []


@pytest.mark.parametrize("script", ["install.sh", "install.ps1"])
def test_the_installed_version_brings_the_plugin_and_can_be_told_not_to(script: str) -> None:
    """Install and update both end with the new executable updating /acg.

    The installer comes from the release being installed, so the step runs
    in the new version even when an older acg started the update.
    """
    text = (REPO_ROOT / script).read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if "NO_PLUGIN" in line)

    assert "Installation" not in line
    assert "__claude-plugin" in text
    assert "__refresh-hooks" in text


def test_the_marketplace_follows_this_release_not_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """On main, Claude Code moved /acg ahead of the CLI by itself."""
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.106")
    seen = _fake(monkeypatch, [], [])

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [
        ["plugin", "marketplace", "add", "CSL426/ai-config#v1.0.106"],
        ["plugin", "install", "acg@acg", "--scope", "user"],
    ]


@pytest.mark.parametrize("market", [
    {"name": "acg"},                       # 以前加的,追 main
    {"name": "acg", "ref": "v1.0.105"},   # 上一版
])
def test_a_marketplace_on_another_ref_is_moved_to_this_release(
    monkeypatch: pytest.MonkeyPatch, market: dict,
) -> None:
    """Adding the same name again keeps the old ref, so it is removed and re-added."""
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.106")
    seen = _fake(monkeypatch, USER_ACG, [market])

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [
        ["plugin", "marketplace", "remove", "acg"],
        ["plugin", "marketplace", "add", "CSL426/ai-config#v1.0.106"],
        ["plugin", "install", "acg@acg", "--scope", "user"],
    ]


def test_a_marketplace_already_on_this_release_is_only_updated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.106")
    seen = _fake(monkeypatch, USER_ACG, [{"name": "acg", "ref": "v1.0.106"}])

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [["plugin", "update", "acg@acg"]]


def test_a_version_without_a_tag_falls_back_to_the_default_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source checkout reports a version that has not been released yet."""
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v9.9.9")
    seen: list = []

    def run(argv, **kwargs):
        args = list(argv[1:])
        seen.append(args)
        if args[-1:] == ["--json"]:
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        code = 1 if args[-1].endswith("#v9.9.9") else 0
        return subprocess.CompletedProcess(argv, code, "done", "no such ref" if code else "")

    monkeypatch.setattr(claude_plugin.subprocess, "run", run)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: "/bin/claude")
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: None)
    monkeypatch.delenv(claude_plugin.OPT_OUT, raising=False)
    monkeypatch.delattr(claude_plugin.sys, "frozen", raising=False)

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [
        ["plugin", "marketplace", "add", "CSL426/ai-config#v9.9.9"],
        ["plugin", "marketplace", "add", "CSL426/ai-config"],
        ["plugin", "install", "acg@acg", "--scope", "user"],
    ]


def test_the_release_ref_is_this_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import version

    monkeypatch.undo()
    monkeypatch.setattr(version, "current_version", lambda: "1.0.106")
    assert claude_plugin._release_ref() == "v1.0.106"
    monkeypatch.setattr(version, "current_version", lambda: "unknown")
    assert claude_plugin._release_ref() is None


def test_a_packaged_build_does_not_fall_back_to_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its tag exists; a failed add is the network, and main would unpin it again."""
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.106")
    monkeypatch.setattr(claude_plugin.sys, "frozen", True, raising=False)
    seen = _fake(monkeypatch, [], [], failing=("marketplace",))

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [["plugin", "marketplace", "add", "CSL426/ai-config#v1.0.106"]]


def test_a_marketplace_that_will_not_go_is_left_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-adding without removing keeps the old ref; do not reinstall for nothing."""
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.106")
    seen = _fake(monkeypatch, USER_ACG, [{"name": "acg"}], failing=("marketplace",))

    claude_plugin.ensure("CSL426/ai-config")

    assert _mutations(seen) == [["plugin", "marketplace", "remove", "acg"]]


# --- Codex ----------------------------------------------------------------


_CODEX_HELP_ADD = (
    "Manage Codex plugins\n\nUsage: codex plugin [OPTIONS] <COMMAND>\n\nCommands:\n"
    "  add          Install a plugin\n"
    "  list         List plugins\n"
    "  marketplace  Manage marketplaces\n"
    "  remove       Uninstall a plugin\n"
    "  help         Print help\n\nOptions:\n  -h, --help\n"
)


def _write_plugin_dir(root: Path, version: str) -> Path:
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "acg", "version": version}), encoding="utf-8",
    )
    (root / "skills" / "acg").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "acg" / "SKILL.md").write_text("---\nname: acg\n---\n", encoding="utf-8")
    return root


def _fake_codex(
    monkeypatch: pytest.MonkeyPatch,
    home: Path,
    *,
    help_text: str = _CODEX_HELP_ADD,
    failing: "set[str] | tuple[str, ...]" = (),
    ref: "str | None" = "v1.0.178",
) -> list[tuple[list[str], str]]:
    calls: list[tuple[list[str], str]] = []

    def run(argv, **kwargs):
        args = list(argv[1:])
        env = kwargs.get("env") or {}
        codex_home = str(env.get("CODEX_HOME", ""))
        calls.append((args, codex_home))
        if args == ["plugin", "--help"]:
            return subprocess.CompletedProcess(argv, 0, help_text, "")
        verb = args[1] if len(args) > 1 else ""
        subverb = args[2] if len(args) > 2 else ""
        if verb in failing or f"{verb}:{subverb}" in failing or codex_home in failing:
            return subprocess.CompletedProcess(argv, 1, "", "Error: refused by test")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(claude_plugin, "HOME", home)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: "/bin/codex")
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: ref)
    monkeypatch.setattr(claude_plugin.subprocess, "run", run)
    monkeypatch.delenv(claude_plugin.OPT_OUT, raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return calls


def _codex_mutations(calls: list[tuple[list[str], str]]) -> list[tuple[list[str], str]]:
    return [(args, ch) for args, ch in calls if args != ["plugin", "--help"]]


def test_codex_installs_with_pinned_ref_and_codex_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("", encoding="utf-8")
    calls = _fake_codex(monkeypatch, tmp_path, ref="v1.0.178")

    claude_plugin.ensure("CSL426/ai-config")

    assert _codex_mutations(calls) == [
        (["plugin", "marketplace", "add", "CSL426/ai-config", "--ref", "v1.0.178"], str(codex_home)),
        (["plugin", "add", "acg@acg"], str(codex_home)),
    ]


def test_codex_enables_each_home_with_separate_config_and_deduplicates_shared_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Homes sharing plugins/ via symlink but with separate config.toml files
    must each enable acg@acg (real plugins/ owner first); aliases sharing the
    same resolved config.toml are deduplicated, and empty dirs are ignored."""
    default = tmp_path / ".codex"
    (default / "plugins").mkdir(parents=True)
    (default / "config.toml").write_text("", encoding="utf-8")

    # Separate config.toml + symlinked plugins/ -> MUST also get enabled.
    shared = tmp_path / ".codex-csl"
    shared.mkdir()
    (shared / "config.toml").write_text("", encoding="utf-8")
    try:
        (shared / "plugins").symlink_to(default / "plugins", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    # Home symlink pointing to default (same resolved config.toml) -> deduplicated.
    (tmp_path / ".codex-alias").symlink_to(default, target_is_directory=True)

    # Even when the symlinked sharer sorts alphabetically before the real
    # plugins/ owner, the real owner runs first, followed by the sharer.
    work_real = tmp_path / ".codex-work-real"
    (work_real / "plugins").mkdir(parents=True)
    (work_real / "config.toml").write_text("", encoding="utf-8")
    work_sharer = tmp_path / ".codex-work-alias"
    work_sharer.mkdir()
    (work_sharer / "config.toml").write_text("", encoding="utf-8")
    (work_sharer / "plugins").symlink_to(work_real / "plugins", target_is_directory=True)

    # Not a real Codex home (no config.toml / auth.json / plugins)
    (tmp_path / ".codex-empty").mkdir()

    calls = _fake_codex(monkeypatch, tmp_path, ref="v1.0.178")

    claude_plugin.ensure("CSL426/ai-config")

    homes_used = [ch for _, ch in _codex_mutations(calls)]
    assert homes_used == [
        str(default), str(default),
        str(shared), str(shared),
        str(work_real), str(work_real),
        str(work_sharer), str(work_sharer),
    ]


def test_codex_shared_plugins_skips_redundant_upgrade_and_reports_per_home_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unpinned sync upgrades shared plugins/ once; per-home status checks each config.toml."""
    default = tmp_path / ".codex"
    (default / "plugins").mkdir(parents=True)
    (default / "config.toml").write_text(
        '[marketplaces.acg]\nsource = "CSL426/ai-config"\n\n[plugins."acg@acg"]\nenabled = true\n',
        encoding="utf-8",
    )
    _write_plugin_dir(default / "plugins" / "cache" / "acg" / "acg" / "1.0.178", "1.0.178")

    sharer_enabled = tmp_path / ".codex-b"
    sharer_enabled.mkdir()
    (sharer_enabled / "config.toml").write_text(
        '[marketplaces.acg]\nsource = "CSL426/ai-config"\n\n[plugins."acg@acg"]\nenabled = true\n',
        encoding="utf-8",
    )
    try:
        (sharer_enabled / "plugins").symlink_to(default / "plugins", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    sharer_missing = tmp_path / ".codex-c"
    sharer_missing.mkdir()
    (sharer_missing / "config.toml").write_text(
        '[marketplaces.acg]\nsource = "CSL426/ai-config"\n',
        encoding="utf-8",
    )
    (sharer_missing / "plugins").symlink_to(default / "plugins", target_is_directory=True)

    calls = _fake_codex(monkeypatch, tmp_path, ref=None)
    status = claude_plugin.plugin_status()
    assert status["codex"]["homes"] == {
        ".codex": "1.0.178",
        ".codex-b": "1.0.178",
        ".codex-c": None,
    }

    claude_plugin.ensure("CSL426/ai-config")
    # default upgrades shared plugins once; sharer_enabled skips redundant upgrade/add;
    # sharer_missing already has [marketplaces.acg] so only runs `plugin add`.
    assert _codex_mutations(calls) == [
        (["plugin", "marketplace", "upgrade", "acg"], str(default)),
        (["plugin", "add", "acg@acg"], str(default)),
        (["plugin", "add", "acg@acg"], str(sharer_missing)),
    ]


def test_codex_external_env_stays_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_default = tmp_path / "home" / ".codex"
    real_default.mkdir(parents=True)
    (real_default / "config.toml").write_text("", encoding="utf-8")
    throwaway = tmp_path / "throwaway-codex"
    throwaway.mkdir()

    calls = _fake_codex(monkeypatch, tmp_path / "home", ref="v1.0.178")
    monkeypatch.setenv("CODEX_HOME", str(throwaway))

    claude_plugin.ensure("CSL426/ai-config")

    assert _codex_mutations(calls) == [
        (["plugin", "marketplace", "add", "CSL426/ai-config", "--ref", "v1.0.178"], str(throwaway)),
        (["plugin", "add", "acg@acg"], str(throwaway)),
    ]


@pytest.mark.parametrize("toml_text", [
    '[marketplaces.acg]\nsource = "https://github.com/CSL426/ai-config.git"\n',
    '[marketplaces.acg]\nsource = "https://github.com/CSL426/ai-config.git"\nref = "v1.0.175"\n',
])
def test_codex_moves_marketplace_when_ref_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml_text: str,
) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        toml_text + '\n[plugins."acg@acg"]\nenabled = true\n', encoding="utf-8",
    )
    calls = _fake_codex(monkeypatch, tmp_path, ref="v1.0.178")

    claude_plugin.ensure("CSL426/ai-config")

    assert _codex_mutations(calls) == [
        (["plugin", "marketplace", "remove", "acg"], str(codex_home)),
        (["plugin", "marketplace", "add", "CSL426/ai-config", "--ref", "v1.0.178"], str(codex_home)),
        (["plugin", "add", "acg@acg"], str(codex_home)),
    ]


def test_codex_skips_when_already_at_this_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        '[marketplaces.acg]\nref = "v1.0.178"\n\n[plugins."acg@acg"]\nenabled = true\n',
        encoding="utf-8",
    )
    _write_plugin_dir(codex_home / "plugins" / "cache" / "acg" / "acg" / "1.0.178", "1.0.178")
    calls = _fake_codex(monkeypatch, tmp_path, ref="v1.0.178")

    claude_plugin.ensure("CSL426/ai-config")

    assert _codex_mutations(calls) == []


def test_codex_unreleased_source_falls_back_but_frozen_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("", encoding="utf-8")

    def make_runner(calls_out: list):
        def run(argv, **kwargs):
            args = list(argv[1:])
            calls_out.append(args)
            if args == ["plugin", "--help"]:
                return subprocess.CompletedProcess(argv, 0, _CODEX_HELP_ADD, "")
            code = 1 if "--ref" in args else 0
            return subprocess.CompletedProcess(argv, code, "ok", "Error: no such ref" if code else "")
        return run

    monkeypatch.setattr(claude_plugin, "HOME", tmp_path)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: "/bin/codex")
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v9.9.9")
    monkeypatch.delenv(claude_plugin.OPT_OUT, raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)

    # Non-frozen falls back
    src_calls: list = []
    monkeypatch.setattr(claude_plugin.subprocess, "run", make_runner(src_calls))
    monkeypatch.delattr(claude_plugin.sys, "frozen", raising=False)
    claude_plugin.ensure("CSL426/ai-config")
    assert [a for a in src_calls if a != ["plugin", "--help"]] == [
        ["plugin", "marketplace", "add", "CSL426/ai-config", "--ref", "v9.9.9"],
        ["plugin", "marketplace", "add", "CSL426/ai-config"],
        ["plugin", "add", "acg@acg"],
    ]

    # Frozen never falls back
    frozen_calls: list = []
    monkeypatch.setattr(claude_plugin.subprocess, "run", make_runner(frozen_calls))
    monkeypatch.setattr(claude_plugin.sys, "frozen", True, raising=False)
    claude_plugin.ensure("CSL426/ai-config")
    assert [a for a in frozen_calls if a != ["plugin", "--help"]] == [
        ["plugin", "marketplace", "add", "CSL426/ai-config", "--ref", "v9.9.9"],
    ]


def test_codex_handles_older_verbs_and_unsupported_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("", encoding="utf-8")

    # Older Codex with `install` instead of `add`
    old_help = "Commands:\n  install  Install\n  marketplace  Manage\n"
    calls = _fake_codex(monkeypatch, tmp_path, help_text=old_help, ref="v1.0.178")
    claude_plugin.ensure("CSL426/ai-config")
    assert [a for a, _ in _codex_mutations(calls)] == [
        ["plugin", "marketplace", "add", "CSL426/ai-config", "--ref", "v1.0.178"],
        ["plugin", "install", "acg@acg"],
    ]

    # Very old Codex with only `marketplace`
    calls2 = _fake_codex(monkeypatch, tmp_path, help_text="Commands:\n  marketplace  Manage\n")
    claude_plugin.ensure("CSL426/ai-config")
    assert _codex_mutations(calls2) == []
    assert "不支援 plugin" in capsys.readouterr().out


def test_codex_failed_remove_stops_home_and_failures_are_isolated_across_homes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = tmp_path / ".codex"
    first.mkdir()
    (first / "config.toml").write_text('[marketplaces.acg]\nref = "v1.0.170"\n', encoding="utf-8")
    second = tmp_path / ".codex-work"
    second.mkdir()
    (second / "config.toml").write_text("", encoding="utf-8")

    calls = _fake_codex(monkeypatch, tmp_path, failing={str(first)}, ref="v1.0.178")
    claude_plugin.ensure("CSL426/ai-config")

    assert _codex_mutations(calls) == [
        (["plugin", "marketplace", "remove", "acg"], str(first)),
        (["plugin", "marketplace", "add", "CSL426/ai-config", "--ref", "v1.0.178"], str(second)),
        (["plugin", "add", "acg@acg"], str(second)),
    ]


# --- Antigravity ----------------------------------------------------------


def test_agy_uses_claude_cache_of_matching_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude_cache = _write_plugin_dir(
        tmp_path / ".claude" / "plugins" / "cache" / "acg" / "acg" / "1.0.178", "1.0.178",
    )
    seen: list[list[str]] = []

    def run(argv, **kwargs):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(claude_plugin, "HOME", tmp_path)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: "/bin/agy")
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.178")
    monkeypatch.setattr(claude_plugin.subprocess, "run", run)
    monkeypatch.delenv(claude_plugin.OPT_OUT, raising=False)

    claude_plugin.ensure("CSL426/ai-config")

    assert seen == [["/bin/agy", "plugin", "install", str(claude_cache)]]


def _agy_that_cannot_swap_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, breaks_everywhere: bool = False,
) -> "tuple[Path, list[str]]":
    """An open Antigravity holds the installed folder; an empty home works."""
    source = _write_plugin_dir(
        tmp_path / ".claude" / "plugins" / "cache" / "acg" / "acg" / "1.0.197", "1.0.197")
    (source / "skills" / "new").mkdir(parents=True)
    (source / "skills" / "new" / "SKILL.md").write_text("new", encoding="utf-8")
    root = _write_plugin_dir(tmp_path / ".gemini" / "config" / "plugins" / "acg", "1.0.182")
    (root / "skills" / "gone").mkdir(parents=True)
    (root / "skills" / "gone" / "SKILL.md").write_text("old", encoding="utf-8")
    (root / ".in_use").mkdir()
    (root / ".in_use" / "4242").write_text("", encoding="utf-8")
    said: list[str] = []

    def run(argv, env=None, **kwargs):
        if env is None or breaks_everywhere:
            return subprocess.CompletedProcess(argv, 1, "", "plugin is in use by another process: Access is denied.")
        shutil.copytree(argv[-1], Path(env["HOME"]) / ".gemini" / "config" / "plugins" / "acg")
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(claude_plugin, "HOME", tmp_path)
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: "/bin/agy")
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.197")
    monkeypatch.setattr(claude_plugin.subprocess, "run", run)
    monkeypatch.setattr(claude_plugin, "log_warn", said.append)
    return root, said


def test_agy_plugin_is_updated_while_an_antigravity_is_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-24: under acg 1.0.196 the plugin was still 1.0.182, because the editor was never closed."""
    root, said = _agy_that_cannot_swap_the_folder(tmp_path, monkeypatch)

    claude_plugin._ensure_agy("CSL426/ai-config")

    assert said == [] and claude_plugin._agy_installed_version() == "1.0.197"
    assert (root / "skills" / "new" / "SKILL.md").read_text(encoding="utf-8") == "new"
    assert not (root / "skills" / "gone").exists()
    assert (root / ".in_use" / "4242").exists()
    assert not list(root.rglob(".acg-*"))


def test_a_half_done_agy_update_still_counts_as_the_old_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, said = _agy_that_cannot_swap_the_folder(tmp_path, monkeypatch)
    replace = os.replace

    def locked(source, target):
        if Path(target).name == "SKILL.md":
            raise PermissionError("Access is denied")
        replace(source, target)

    monkeypatch.setattr(claude_plugin.os, "replace", locked)
    claude_plugin._ensure_agy("CSL426/ai-config")

    assert len(said) == 1 and claude_plugin._agy_installed_version() == "1.0.182"
    assert (root / "skills" / "gone" / "SKILL.md").exists() and not list(root.rglob(".acg-*"))


def test_an_agy_that_installs_nowhere_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, said = _agy_that_cannot_swap_the_folder(tmp_path, monkeypatch, breaks_everywhere=True)
    claude_plugin._ensure_agy("CSL426/ai-config")
    assert len(said) == 1 and "in use" in said[0]
    assert claude_plugin._agy_installed_version() == "1.0.182"


def test_agy_uses_codex_cache_or_bundled_plugin_when_claude_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("", encoding="utf-8")
    codex_cache = _write_plugin_dir(
        codex_home / "plugins" / "cache" / "acg" / "acg" / "1.0.178", "1.0.178",
    )
    seen: list[list[str]] = []

    def run(argv, **kwargs):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(claude_plugin, "HOME", tmp_path)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: "/bin/agy")
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.178")
    monkeypatch.setattr(claude_plugin.subprocess, "run", run)
    monkeypatch.delenv(claude_plugin.OPT_OUT, raising=False)

    claude_plugin.ensure("CSL426/ai-config")
    assert seen == [["/bin/agy", "plugin", "install", str(codex_cache)]]

    # Remove Codex cache and test bundled _MEIPASS/plugin in frozen mode
    import shutil
    shutil.rmtree(codex_home)
    bundle = tmp_path / "meipass"
    bundled_plugin = _write_plugin_dir(bundle / "plugin", "1.0.178")
    monkeypatch.setattr(claude_plugin.sys, "frozen", True, raising=False)
    monkeypatch.setattr(claude_plugin.sys, "_MEIPASS", str(bundle), raising=False)
    seen.clear()

    claude_plugin.ensure("CSL426/ai-config")
    assert seen == [["/bin/agy", "plugin", "install", str(bundled_plugin)]]


def test_agy_extracts_from_release_tarball_when_no_local_copy_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Build a synthetic release archive containing ai-config-1.0.178/plugin/...
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        manifest = json.dumps({"name": "acg", "version": "1.0.178"}).encode("utf-8")
        info = tarfile.TarInfo("ai-config-1.0.178/plugin/.claude-plugin/plugin.json")
        info.size = len(manifest)
        tar.addfile(info, io.BytesIO(manifest))
        skill = b"---\nname: acg\n---\n"
        sinfo = tarfile.TarInfo("ai-config-1.0.178/plugin/skills/acg/SKILL.md")
        sinfo.size = len(skill)
        tar.addfile(sinfo, io.BytesIO(skill))
    tarball_bytes = buf.getvalue()

    fetched: list[str] = []
    installed_dirs: list[Path] = []
    manifest_seen: list[bool] = []

    def fake_fetch(url: str, dest: Path) -> None:
        fetched.append(url)
        dest.write_bytes(tarball_bytes)

    def run(argv, **kwargs):
        plugin_dir = Path(argv[3])
        installed_dirs.append(plugin_dir)
        manifest_seen.append((plugin_dir / ".claude-plugin" / "plugin.json").is_file())
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(claude_plugin, "HOME", tmp_path)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: "/bin/agy")
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.178")
    monkeypatch.setattr(claude_plugin.sys, "frozen", True, raising=False)
    monkeypatch.delattr(claude_plugin.sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(claude_plugin, "_fetch_tarball", fake_fetch)
    monkeypatch.setattr(claude_plugin.subprocess, "run", run)
    monkeypatch.delenv(claude_plugin.OPT_OUT, raising=False)

    claude_plugin.ensure("CSL426/ai-config")

    assert fetched == ["https://github.com/CSL426/ai-config/archive/refs/tags/v1.0.178.tar.gz"]
    assert manifest_seen == [True]
    # Temporary directory is cleaned up after agy plugin install returns
    assert installed_dirs and not installed_dirs[0].exists()


def test_agy_skips_when_already_at_this_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = tmp_path / ".gemini" / "config" / "plugins" / "acg"
    installed.mkdir(parents=True)
    (installed / "plugin.json").write_text(json.dumps({"name": "acg", "version": "1.0.178"}), encoding="utf-8")

    seen: list = []
    monkeypatch.setattr(claude_plugin, "HOME", tmp_path)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: None)
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: "/bin/agy")
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.178")
    monkeypatch.setattr(claude_plugin.subprocess, "run", lambda *a, **k: seen.append(a))
    monkeypatch.delenv(claude_plugin.OPT_OUT, raising=False)

    claude_plugin.ensure("CSL426/ai-config")
    assert seen == []


# --- Multi-tool isolation & status ----------------------------------------


def test_tool_failures_are_isolated_and_do_not_fail_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("", encoding="utf-8")
    _write_plugin_dir(tmp_path / ".claude" / "plugins" / "cache" / "acg" / "acg" / "1.0.178", "1.0.178")

    seen_tools: list[str] = []

    def run(argv, **kwargs):
        exe = os.path.basename(argv[0])
        seen_tools.append(exe)
        if exe == "claude":
            raise OSError("claude crashed")
        if exe == "codex":
            if argv[1:] == ["plugin", "--help"]:
                return subprocess.CompletedProcess(argv, 0, _CODEX_HELP_ADD, "")
            return subprocess.CompletedProcess(argv, 1, "", "Error: codex offline")
        return subprocess.CompletedProcess(argv, 0, "installed", "")

    monkeypatch.setattr(claude_plugin, "HOME", tmp_path)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: "/bin/claude")
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: "/bin/codex")
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: "/bin/agy")
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.178")
    monkeypatch.setattr(claude_plugin.subprocess, "run", run)
    monkeypatch.setattr(update, "_run_update", lambda version=None: 0)
    monkeypatch.setattr(update, "_refresh_after_update", lambda: None)
    monkeypatch.delenv(claude_plugin.OPT_OUT, raising=False)

    assert update.run_update() == 0
    assert {"claude", "codex", "agy"} <= set(seen_tools)
    out = capsys.readouterr().out
    assert "claude crashed" in out
    assert "codex offline" in out
    assert "Antigravity" in out


def test_opting_out_skips_claude_codex_and_agy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list = []
    monkeypatch.setattr(claude_plugin, "HOME", tmp_path)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: "/bin/claude")
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: "/bin/codex")
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: "/bin/agy")
    monkeypatch.setattr(claude_plugin.subprocess, "run", lambda *a, **k: seen.append(a))
    monkeypatch.setenv(claude_plugin.OPT_OUT, "1")

    claude_plugin.ensure("CSL426/ai-config")
    assert seen == []


def test_plugin_status_and_report_cover_each_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # Claude: installed 1.0.178
    reg = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(
        json.dumps({"plugins": {"acg@acg": [{"scope": "user", "version": "1.0.178"}]}}),
        encoding="utf-8",
    )
    # Codex: two distinct homes, one on 1.0.175, one missing
    c1 = tmp_path / ".codex"
    c1.mkdir()
    (c1 / "config.toml").write_text('[plugins."acg@acg"]\nenabled = true\n', encoding="utf-8")
    _write_plugin_dir(c1 / "plugins" / "cache" / "acg" / "acg" / "1.0.175", "1.0.175")
    c2 = tmp_path / ".codex-work"
    c2.mkdir()
    (c2 / "config.toml").write_text("", encoding="utf-8")
    # agy: installed 1.0.160 (behind CLI 1.0.178)
    agy_dir = tmp_path / ".gemini" / "config" / "plugins" / "acg"
    agy_dir.mkdir(parents=True)
    (agy_dir / "plugin.json").write_text(json.dumps({"name": "acg", "version": "1.0.160"}), encoding="utf-8")

    monkeypatch.setattr(claude_plugin, "HOME", tmp_path)
    monkeypatch.setattr(claude_plugin, "claude_binary", lambda: "/bin/claude")
    monkeypatch.setattr(claude_plugin, "codex_binary", lambda: "/bin/codex")
    monkeypatch.setattr(claude_plugin, "agy_binary", lambda: "/bin/agy")
    monkeypatch.setattr(claude_plugin, "_release_ref", lambda: "v1.0.178")

    status = claude_plugin.plugin_status()
    assert status["claude"] == {"available": True, "version": "1.0.178"}
    assert status["codex"]["homes"] == {".codex": "1.0.175", ".codex-work": None}
    assert status["agy"] == {"available": True, "version": "1.0.160"}

    claude_plugin.report_plugin_status("all")
    out = capsys.readouterr().out
    assert "claude: 1.0.178" in out
    assert ".codex: 1.0.175" in out
    assert ".codex-work: not installed" in out
    assert "agy: 1.0.160" in out


def test_agy_tarball_extract_rejects_path_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        payload = b"evil"
        info = tarfile.TarInfo("repo-1.0.0/plugin/../../escape.txt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    with pytest.raises(ValueError, match="unsafe archive path"):
        claude_plugin._extract_plugin_from_tarball(archive, tmp_path / "out")


def test_fetch_tarball_enforces_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_plugin, "_MAX_TARBALL_BYTES", 64)
    monkeypatch.setattr(claude_plugin, "_CHUNK_SIZE", 16)

    class FakeResponse:
        def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
            self._buf = io.BytesIO(body)
            self.headers = headers or {}

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    dest = tmp_path / "out.tar.gz"
    # Declared Content-Length over limit
    monkeypatch.setattr(
        claude_plugin, "urlopen",
        lambda req, timeout=0: FakeResponse(b"small", {"Content-Length": "100"}),
    )
    with pytest.raises(ValueError, match="exceeds 64 bytes"):
        claude_plugin._fetch_tarball("https://github.com/example/repo/archive/HEAD.tar.gz", dest)
    assert not dest.exists()

    # Streaming body over limit without Content-Length
    monkeypatch.setattr(
        claude_plugin, "urlopen",
        lambda req, timeout=0: FakeResponse(b"x" * 100),
    )
    with pytest.raises(ValueError, match="exceeds 64 bytes"):
        claude_plugin._fetch_tarball("https://github.com/example/repo/archive/HEAD.tar.gz", dest)
    assert not dest.exists()


def test_extract_plugin_from_tarball_enforces_size_and_file_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Extracted byte cap
    big_archive = tmp_path / "big.tar.gz"
    with tarfile.open(big_archive, "w:gz") as tar:
        payload = b"a" * 200
        info = tarfile.TarInfo("repo-1.0.0/plugin/data.txt")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    monkeypatch.setattr(claude_plugin, "_MAX_EXTRACTED_BYTES", 100)
    with pytest.raises(ValueError, match="exceeds 100 bytes"):
        claude_plugin._extract_plugin_from_tarball(big_archive, tmp_path / "out1")

    # Extracted file count cap
    monkeypatch.setattr(claude_plugin, "_MAX_EXTRACTED_BYTES", 10_000)
    monkeypatch.setattr(claude_plugin, "_MAX_EXTRACTED_FILES", 2)
    many_archive = tmp_path / "many.tar.gz"
    with tarfile.open(many_archive, "w:gz") as tar:
        for i in range(3):
            payload = b"x"
            info = tarfile.TarInfo(f"repo-1.0.0/plugin/f{i}.txt")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    with pytest.raises(ValueError, match="exceeds 2 files"):
        claude_plugin._extract_plugin_from_tarball(many_archive, tmp_path / "out2")


def test_codex_plugin_homes_rejects_symlinks_escaping_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    (outside / "config.toml").write_text("", encoding="utf-8")
    (outside / "plugins").mkdir()

    good = home / ".codex"
    good.mkdir()
    (good / "config.toml").write_text("", encoding="utf-8")

    bad_dir = home / ".codex-link"
    bad_cfg = home / ".codex-badcfg"
    bad_plug = home / ".codex-badplug"
    bad_cfg.mkdir()
    bad_plug.mkdir()
    (bad_plug / "config.toml").write_text("", encoding="utf-8")
    try:
        bad_dir.symlink_to(outside, target_is_directory=True)
        (bad_cfg / "config.toml").symlink_to(outside / "config.toml")
        (bad_plug / "plugins").symlink_to(outside / "plugins", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    monkeypatch.setattr(claude_plugin, "HOME", home)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert claude_plugin.codex_plugin_homes() == [good]

    # When default ~/.codex itself escapes $HOME and no valid homes remain, return [].
    import shutil
    shutil.rmtree(good)
    good.symlink_to(outside, target_is_directory=True)
    assert claude_plugin.codex_plugin_homes() == []

    # Explicit CODEX_HOME symlink pointing outside $HOME is also rejected.
    explicit_link = tmp_path / "explicit-link"
    explicit_link.symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("CODEX_HOME", str(explicit_link))
    assert claude_plugin.codex_plugin_homes() == []


def test_local_plugin_source_rejects_symlinks_escaping_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    outside_plugin = _write_plugin_dir(tmp_path / "outside-plugin", "1.0.178")
    home.mkdir()
    claude_parent = home / ".claude" / "plugins" / "cache" / "acg" / "acg"
    claude_parent.mkdir(parents=True)
    try:
        (claude_parent / "1.0.178").symlink_to(outside_plugin, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    monkeypatch.setattr(claude_plugin, "HOME", home)
    monkeypatch.setattr(claude_plugin.sys, "frozen", True, raising=False)
    monkeypatch.delattr(claude_plugin.sys, "_MEIPASS", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert claude_plugin._local_plugin_source("1.0.178") is None

    # A plain cache directory containing an escaping file symlink must also be rejected.
    (claude_parent / "1.0.178").unlink()
    local_copy = _write_plugin_dir(claude_parent / "1.0.178", "1.0.178")
    outside_secret = tmp_path / "secret.md"
    outside_secret.write_text("secret", encoding="utf-8")
    (local_copy / "escape.md").symlink_to(outside_secret)
    assert claude_plugin._local_plugin_source("1.0.178") is None

    # Removing the escaping file symlink makes it valid again.
    (local_copy / "escape.md").unlink()
    assert claude_plugin._local_plugin_source("1.0.178") == local_copy


@pytest.mark.parametrize("bad_repo", [
    "", "onlyone", "a/b/c", "owner/../../other", "owner/repo?x=1",
    "https://github.com/a/b", "-owner/repo", "owner/-repo", "./repo", "owner/..",
])
def test_download_plugin_source_rejects_invalid_repository(tmp_path: Path, bad_repo: str) -> None:
    with pytest.raises(ValueError, match="invalid plugin repository"):
        claude_plugin._download_plugin_source(bad_repo, "v1.0.178", tmp_path)


def test_download_plugin_source_rejects_invalid_ref(tmp_path: Path) -> None:
    for bad_ref in ("../main", "v1/../../x", "v1?q=1", "-v1"):
        with pytest.raises(ValueError, match="invalid plugin release ref"):
            claude_plugin._download_plugin_source("example/repo", bad_ref, tmp_path)


def test_fetch_tarball_refuses_https_to_http_redirect_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib.request import Request

    handler = claude_plugin._HttpsOnlyRedirectHandler()
    req = Request("https://github.com/example/repo/archive/HEAD.tar.gz")
    for bad_target in (
        "http://evil.example/archive.tar.gz",
        "ftp://evil.example/archive.tar.gz",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError, match="non-HTTPS redirect"):
            handler.redirect_request(req, io.BytesIO(), 302, "Found", {}, bad_target)

    ok_req = handler.redirect_request(
        req, io.BytesIO(), 302, "Found", {}, "https://codeload.github.com/example/repo/tar.gz/HEAD",
    )
    assert ok_req is not None and ok_req.full_url.startswith("https://codeload.github.com/")

    with pytest.raises(ValueError, match="non-HTTPS"):
        claude_plugin._HTTPS_OPENER.open(Request("http://example.com/a.tar.gz"))

    class DowngradedResponse:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def geturl(self) -> str:
            return "http://downgraded.example/a.tar.gz"

        def read(self, n: int = -1) -> bytes:
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(claude_plugin, "urlopen", lambda r, timeout=0: DowngradedResponse())
    dest = tmp_path / "out.tar.gz"
    with pytest.raises(ValueError, match="non-HTTPS redirect"):
        claude_plugin._fetch_tarball("https://github.com/example/repo/archive/HEAD.tar.gz", dest)
    assert not dest.exists()


def test_extract_plugin_from_tarball_caps_entire_decompressed_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "bomb.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        skipped = tarfile.TarInfo("repo-1.0.0/other/skipped.bin")
        skipped.size = 512 * 1024
        tar.addfile(skipped, io.BytesIO(b"\x00" * skipped.size))
        manifest = json.dumps({"name": "acg", "version": "1.0.0"}).encode("utf-8")
        mi = tarfile.TarInfo("repo-1.0.0/plugin/.claude-plugin/plugin.json")
        mi.size = len(manifest)
        tar.addfile(mi, io.BytesIO(manifest))

    monkeypatch.setattr(claude_plugin, "_MAX_DECOMPRESSED_BYTES", 64 * 1024)
    with pytest.raises(ValueError, match="decompressed plugin archive exceeds"):
        claude_plugin._extract_plugin_from_tarball(archive, tmp_path / "out")


def test_codex_marketplace_and_cache_rolled_back_on_add_or_install_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / ".codex"
    home.mkdir()
    (home / "config.toml").write_text(
        '[marketplaces.acg]\n'
        'source = "https://github.com/CSL426/ai-config.git"\n'
        'ref = "v1.0.175"\n\n'
        '[plugins."acg@acg"]\nenabled = true\n',
        encoding="utf-8",
    )
    old_cache = _write_plugin_dir(home / "plugins" / "cache" / "acg" / "acg" / "1.0.175", "1.0.175")
    (old_cache / "sentinel.txt").write_text("v175", encoding="utf-8")

    # Case 1: marketplace add fails after remove -> old marketplace restored, cache stays intact.
    calls_1: list[tuple[str, ...]] = []

    def fail_add(codex, env, *args):
        calls_1.append(args)
        if args == ("marketplace", "add", "CSL426/ai-config", "--ref", "v1.0.178"):
            return subprocess.CompletedProcess(args, 1, "", "Error: network down")
        return subprocess.CompletedProcess(args, 0, "ok", "")

    monkeypatch.setattr(claude_plugin, "_run_codex", fail_add)
    monkeypatch.setattr(claude_plugin.sys, "frozen", True, raising=False)
    assert claude_plugin._ensure_codex_home("codex", home, "add", "CSL426/ai-config", "v1.0.178") is False
    assert calls_1 == [
        ("marketplace", "remove", "acg"),
        ("marketplace", "add", "CSL426/ai-config", "--ref", "v1.0.178"),
        ("marketplace", "add", "https://github.com/CSL426/ai-config.git", "--ref", "v1.0.175"),
    ]
    assert (old_cache / "sentinel.txt").read_text(encoding="utf-8") == "v175"

    # Case 2: plugin add fails after corrupting shared cache -> new marketplace removed,
    # old marketplace restored, and previous cache restored.
    calls_2: list[tuple[str, ...]] = []

    def fail_install(codex, env, *args):
        calls_2.append(args)
        if args == ("add", "acg@acg"):
            import shutil
            shutil.rmtree(home / "plugins" / "cache" / "acg" / "acg")
            (home / "plugins" / "cache" / "acg" / "acg" / "1.0.178").mkdir(parents=True)
            return subprocess.CompletedProcess(args, 1, "", "Error: corrupt download")
        return subprocess.CompletedProcess(args, 0, "ok", "")

    monkeypatch.setattr(claude_plugin, "_run_codex", fail_install)
    assert claude_plugin._ensure_codex_home("codex", home, "add", "CSL426/ai-config", "v1.0.178") is False
    assert calls_2 == [
        ("marketplace", "remove", "acg"),
        ("marketplace", "add", "CSL426/ai-config", "--ref", "v1.0.178"),
        ("add", "acg@acg"),
        ("marketplace", "remove", "acg"),
        ("marketplace", "add", "https://github.com/CSL426/ai-config.git", "--ref", "v1.0.175"),
    ]
    assert (old_cache / "sentinel.txt").read_text(encoding="utf-8") == "v175"
    assert not (home / "plugins" / "cache" / "acg" / "acg" / "1.0.178").exists()
