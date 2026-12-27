"""Herdr sync entry points use only fixture files and a stub executable."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from accept_test_helpers import run_accepting
from test_commands import make_full_repo
from test_gui_preview_flow import _drive

from ai_config import herdr, push_preflight

_STUB = r"""
import json
import os
import sys
from pathlib import Path

root = Path(os.environ["TEST_HERDR_ROOT"])
args = sys.argv[1:]
if args == ["--help"]:
    print(f"Config: {root / 'config.toml'}")
    sys.exit(0)
if args == ["integration", "status"]:
    if os.environ.get("TEST_HERDR_NO_INTEGRATION") == "1":
        sys.exit(2)
    state_file = root / "integrations.json"
    states = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    home = Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME") or str(home / ".codex"))
    specs = [
        ("claude", "claude", home / ".claude" / "hooks" / "herdr-agent-state.sh", "v11"),
        ("codex", f"codex:{codex_home}", codex_home / "herdr-agent-state.sh", "v10"),
        ("antigravity-cli", "antigravity-cli", home / ".gemini" / "config" / "hooks" / "herdr-agent-state.sh", "v4"),
    ]
    for name, key, script, default_ver in specs:
        entry = states.get(key, states.get(name))
        if entry is None:
            print(f"{name}: current ({default_ver}) ({script})")
        else:
            st = entry["state"]
            ver = entry.get("version", "")
            if st == "not installed":
                print(f"{name}: not installed ({script})")
            else:
                print(f"{name}: {st} ({ver}) ({script})")
    sys.exit(0)
with (root / "commands.log").open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if args == ["status", "server", "--json"]:
    print(json.dumps({"running": os.environ.get("TEST_HERDR_DOWN") != "1"}))
elif args == ["server", "reload-config"]:
    sys.exit(int(os.environ.get("TEST_HERDR_RELOAD_EXIT", "0")))
elif args[:2] == ["integration", "install"] and len(args) == 3:
    target = args[2]
    home = Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME") or str(home / ".codex"))
    with (root / "integration-installs.log").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"target": target, "codex_home": os.environ.get("CODEX_HOME")}) + "\n")
    state_file = root / "integrations.json"
    states = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    if target == "codex":
        codex_home.mkdir(parents=True, exist_ok=True)
        script = codex_home / "herdr-agent-state.sh"
        script.write_text("#!/bin/sh\n# installed by herdr\n# HERDR_INTEGRATION_ID=codex\n", encoding="utf-8")
        literal = "'" + str(script).replace("'", "'\"'\"'") + "'"
        (codex_home / "hooks.json").write_text(json.dumps({
            "hooks": {"SessionStart": [{"hooks": [
                {"type": "command", "command": f"bash {literal} session", "timeout": 10}
            ]}]}
        }), encoding="utf-8")
        states[f"codex:{codex_home}"] = {"state": "current", "version": "v10"}
    elif target == "claude":
        states["claude"] = {"state": "current", "version": "v11"}
    elif target == "antigravity-cli":
        states["antigravity-cli"] = {"state": "current", "version": "v4"}
    else:
        sys.exit(2)
    state_file.write_text(json.dumps(states), encoding="utf-8")
elif args[:1] == ["plugin"]:
    registry = root / "plugins.json"
    installed = json.loads(registry.read_text()) if registry.exists() else []
    if args[1] == "install":
        owner, repo = args[2].split("/", 1)
        source = {"kind": "github", "owner": owner, "repo": repo}
        if "--ref" in args:
            source["requested_ref"] = args[args.index("--ref") + 1]
        installed.append({"plugin_id": repo, "enabled": True, "source": source})
    elif args[1] in ("enable", "disable"):
        plugin_id = args[3] if len(args) > 3 and args[2] == "--" else args[2]
        next(row for row in installed if row["plugin_id"] == plugin_id)["enabled"] = (
            args[1] == "enable"
        )
    else:
        sys.exit(2)
    registry.write_text(json.dumps(installed), encoding="utf-8")
else:
    sys.exit(2)
"""

_MARKER = b'theme = "dark"\r\n'


@pytest.fixture
def setup(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("The end-to-end stub uses a POSIX executable")
    repo, home = make_full_repo(tmp_path.resolve())
    root = home / "config with spaces" / "herdr"
    root.mkdir(parents=True)
    binary = tmp_path / "bin" / "herdr"
    binary.parent.mkdir()
    binary.write_text(f"#!{sys.executable}\n{_STUB}", encoding="utf-8")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TEST_HERDR_ROOT", str(root))
    monkeypatch.setenv("AI_CONFIG_REPO", str(repo))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config with spaces"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    monkeypatch.delenv("HERDR_CONFIG_PATH", raising=False)

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "ai_config", *args], cwd=repo,
            env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
            capture_output=True, text=True, encoding="utf-8", check=False,
        )

    return repo, home, root, cli


def _json(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows), encoding="utf-8")


def _manifest(name, enabled=True, **extra):
    return {"id": name, "source": f"github:example/{name}", "ref": "v1", "enabled": enabled, **extra}


def _installed(name, enabled=True):
    return {"plugin_id": name, "enabled": enabled, "source": {
        "kind": "github", "owner": "example", "repo": name, "requested_ref": "v1",
    }}


def _commands(root):
    path = root / "commands.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_init_and_status_gather_portable_manifest_and_preserve_raw_config(setup, monkeypatch):
    repo, home, root, cli = setup
    config = home / "custom config.toml"
    config.write_bytes(_MARKER)
    monkeypatch.setenv("HERDR_CONFIG_PATH", str(config))
    plugin = _installed("portable")
    plugin["source"].update(subdir="tools/viewer", managed_path=str(root))
    plugin.update(platforms=["linux", "macos"], manifest_path=str(root), actions=[str(root)])
    _json(root / "plugins.json", [plugin, {"plugin_id": "linked", "source": {"kind": "local"}}])
    for runtime_file in ("session.json", "snapshot.json", "herdr.log"):
        (root / runtime_file).write_bytes(b"local state")
    endpoints = home / "state/herdr/client/endpoints.json"
    _json(endpoints, [{"fixture": "local"}])

    result = cli("init", "--category", "herdr")
    assert result.returncode == 0, result.stderr
    assert "skipping non-GitHub source" in result.stdout
    assert (repo / "herdr/config.toml").read_bytes() == _MARKER
    assert {p.name for p in (repo / "herdr").iterdir()} == {"config.toml", "plugins.json"}
    assert json.loads((repo / "herdr/plugins.json").read_bytes()) == [
        _manifest("portable", source="github:example/portable/tools/viewer",
                  platforms=["linux", "macos"]),
    ]
    assert _commands(root) == []
    assert json.loads(endpoints.read_bytes()) == [{"fixture": "local"}]

    config.write_bytes(b'theme = "light"\n')
    result = cli("status")
    assert result.returncode == 0, result.stderr
    assert "Status: herdr" in result.stdout
    assert 'theme = "light"' in result.stdout and "only on this machine" in result.stdout


def test_cli_apply_all_backs_up_and_retries_only_pending_plugin_changes(setup, monkeypatch):
    repo, home, root, cli = setup
    (repo / "herdr").mkdir()
    (repo / "herdr/config.toml").write_bytes(_MARKER)
    (root / "config.toml").write_bytes(b'theme = "light"\n')
    _json(repo / "herdr/plugins.json", [
        _manifest("new", enabled=False), _manifest("existing"),
        _manifest("foreign", platforms=["windows"]),
    ])
    _json(root / "plugins.json", [_installed("extra"), _installed("existing", enabled=False)])
    runtime = root / "session.json"
    runtime.write_bytes(b"local state")
    monkeypatch.setenv("TEST_HERDR_RELOAD_EXIT", "3")

    result = run_accepting(cli, "apply", "all")
    assert result.returncode == 0, result.stderr
    assert "config reload failed (exit 3)" in result.stdout
    assert "extra: only on this machine" in result.stdout
    assert "foreign: skipped on this platform" in result.stdout
    assert _commands(root) == [
        ["status", "server", "--json"], ["server", "reload-config"],
        ["plugin", "enable", "--", "existing"],
        ["plugin", "install", "example/new", "--yes", "--ref", "v1"],
        ["plugin", "disable", "--", "new"],
    ]
    assert (root / "config.toml").read_bytes() == _MARKER
    assert runtime.read_bytes() == b"local state"
    backups = list((home / ".ai-config-backup").glob("*/herdr/config.toml"))
    assert [file.read_bytes() for file in backups] == [b'theme = "light"\n']

    (root / "commands.log").unlink()
    result = cli("apply", "--category", "herdr")
    assert result.returncode == 0, result.stderr
    assert _commands(root) == []


def test_desktop_preview_does_not_run_herdr_commands_and_confirm_applies(setup):
    repo, home, root, _ = setup
    original = b'theme = "light"\n'
    (root / "config.toml").write_bytes(original)
    _json(repo / "herdr/plugins.json", [_manifest("new")])
    (repo / "herdr/config.toml").write_bytes(_MARKER)

    out = _drive(repo, home, [["preview_apply", ["all", "herdr"]]])
    preview = out["preview_apply"]
    assert preview["code"] == 0 and preview["needs_confirmation"], preview
    assert [(c["operation"], c["tool"]) for c in preview["changes"]] == [
        ("modify", "herdr"), ("create", "herdr"),
    ]
    assert (root / "config.toml").read_bytes() == original
    assert _commands(root) == []

    out = _drive(repo, home, [
        ["preview_apply", ["all", "herdr"]],
        ["confirm_apply", "preview_apply"],
    ])
    confirmed = out["confirm_apply"]
    assert confirmed["code"] == 0, confirmed
    assert Path(confirmed["backup_path"]).is_dir()
    assert (root / "config.toml").read_bytes() == _MARKER
    assert _commands(root)[-1] == ["plugin", "install", "example/new", "--yes", "--ref", "v1"]


def test_desktop_refuses_stale_herdr_preview(setup):
    repo, home, root, _ = setup
    live = root / "config.toml"
    live.write_bytes(b'theme = "light"\n')
    (repo / "herdr").mkdir()
    (repo / "herdr/config.toml").write_bytes(_MARKER)
    result = _drive(repo, home, [
        ["preview_apply", ["all", "herdr"]],
        ["touch_live", live.relative_to(home).as_posix()],
        ["confirm_apply", "preview_apply"],
    ])
    assert result["confirm_apply"]["error"] == "STALE_PREVIEW", result
    assert live.read_bytes() == b"edited outside\n"
    assert _commands(root) == []


def test_herdr_keeps_existing_ref_and_aligns_enabled(setup):
    repo, _, root, cli = setup
    _json(repo / "herdr/plugins.json", [_manifest("existing", ref="v2")])
    _json(root / "plugins.json", [_installed("existing", enabled=False)])
    result = run_accepting(cli, "apply", "--category", "herdr")
    assert result.returncode == 0, result.stderr
    assert "retaining existing installation with a different ref" in result.stdout
    assert _commands(root) == [["plugin", "enable", "--", "existing"]]


def test_herdr_missing_is_silent_and_skips_files(setup, monkeypatch):
    repo, home, root, cli = setup
    _json(repo / "herdr/plugins.json", [_manifest("new")])
    monkeypatch.setenv("PATH", str(root))
    for command in ("status", "init", "apply"):
        result = cli(command, "--category", "herdr")
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert not (home / ".ai-config-backup").exists()
    assert not (root / "plugins.json").exists()


def test_herdr_rejects_credential_config_and_registry_links(setup):
    repo, _, root, cli = setup
    suspect = 'api' + '_key = "' + 'a1B2c3D4e5F6g7H8i9J0k1L2' + '"\n'
    (root / "config.toml").write_text(suspect, encoding="utf-8")
    for command in ("init", "status"):
        result = cli(command, "--category", "herdr")
        assert result.returncode == 1
        assert "Potential credentials" in result.stderr
        assert suspect.strip() not in result.stderr + result.stdout
        assert not (repo / "herdr").exists()

    (root / "config.toml").write_bytes(_MARKER)
    (root / "plugins.json").symlink_to(root / "other.json")
    result = cli("init", "--category", "herdr")
    assert result.returncode == 1 and "reparse point" in result.stderr
    assert not (repo / "herdr").exists()


def test_help_discovers_platform_path_and_config_override(tmp_path, monkeypatch):
    default = tmp_path / "AppData" / "With spaces" / "config.toml"
    override = tmp_path / "custom.toml"
    monkeypatch.setattr(herdr.shutil, "which", lambda name: "herdr.exe")

    def run(executable, *args, env, timeout):
        assert timeout == 15
        assert "HERDR_CONFIG_PATH" not in env
        assert args == ("--help",)
        return subprocess.CompletedProcess(executable, 0, f"Config: {default}\r\nLogs: elsewhere")

    monkeypatch.setattr(herdr, "_run", run)
    monkeypatch.delenv("HERDR_CONFIG_PATH", raising=False)
    found = herdr.discover()
    assert found is not None and found.config == default
    monkeypatch.setenv("HERDR_CONFIG_PATH", str(override))
    found = herdr.discover()
    assert found is not None and found.config == override
    assert found.registry == default.with_name("plugins.json")
    for blank in ("", "   ", "\t\n"):
        monkeypatch.setenv("HERDR_CONFIG_PATH", blank)
        found = herdr.discover()
        assert found is not None and found.config == default
    monkeypatch.setenv("HERDR_CONFIG_PATH", "~/custom-herdr/config.toml")
    found = herdr.discover()
    assert found is not None and found.config == (Path("~/custom-herdr/config.toml").expanduser().absolute())
    monkeypatch.setenv("HERDR_CONFIG_PATH", "~/../escape.toml")
    with pytest.raises(ValueError, match=r"\.\."):
        herdr.discover()


def test_herdr_rejects_option_like_plugin_ids() -> None:
    for bad in ("-x", "--help", "--version", ".", "..", ""):
        with pytest.raises(ValueError, match="Invalid Herdr plugin ID"):
            herdr._id(bad)
    assert herdr._id("my-plugin_1.0:a") == "my-plugin_1.0:a"


def test_herdr_plain_file_rejects_symlinked_ancestors_and_herdr_links(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    real_config = root / "dotfiles-config"
    (real_config / "herdr").mkdir(parents=True)
    cfg = real_config / "herdr" / "config.toml"
    cfg.write_bytes(b'theme = "dark"\n')

    linked_config = root / "dot-config"
    try:
        linked_config.symlink_to(real_config, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    # Symlinked grandparent (e.g. ~/.config -> dotfiles) must be rejected.
    via_link = linked_config / "herdr" / "config.toml"
    with pytest.raises(RuntimeError, match="reparse point"):
        herdr.read_config(via_link)
    with pytest.raises(RuntimeError, match="reparse point"):
        herdr._write(via_link, b'theme = "light"\n')

    # Symlinked herdr/ directory itself must be rejected.
    parent_link = root / "other" / "herdr"
    parent_link.parent.mkdir()
    parent_link.symlink_to(real_config / "herdr", target_is_directory=True)
    with pytest.raises(RuntimeError, match="reparse point"):
        herdr.read_config(parent_link / "config.toml")

    # Symlinked file itself must be rejected.
    file_link = real_config / "herdr" / "link.toml"
    file_link.symlink_to(cfg)
    with pytest.raises(RuntimeError, match="reparse point"):
        herdr.read_config(file_link)

    # Plain path works as expected.
    assert herdr.read_config(cfg) == b'theme = "dark"\n'


def test_push_scope_only_admits_the_two_herdr_files():
    files = ["herdr/config.toml", "herdr/plugins.json", "herdr/client/endpoints.json"]
    assert push_preflight._paths_outside(files, ["herdr"]) == files[2:]


def test_parse_integration_status_handles_all_states_and_windows_paths() -> None:
    sample = "\n".join([
        "claude: current (v11) (/home/user/.claude/hooks/herdr-agent-state.sh)",
        "codex: outdated (v1 < v10) (C:\\Users\\demo\\.codex\\herdr-agent-state.ps1)",
        "antigravity-cli: not installed (/home/user/.gemini/config/hooks/herdr-agent-state.sh)",
        "letta (experimental): not installed (/home/user/.letta/herdr-agent-session.sh)",
    ])
    parsed = herdr.parse_integration_status(sample)
    assert parsed == {
        "claude": ("current", "v11", "/home/user/.claude/hooks/herdr-agent-state.sh"),
        "codex": ("outdated", "v1 < v10", "C:\\Users\\demo\\.codex\\herdr-agent-state.ps1"),
        "antigravity-cli": ("not installed", "", "/home/user/.gemini/config/hooks/herdr-agent-state.sh"),
        "letta": ("not installed", "", "/home/user/.letta/herdr-agent-session.sh"),
    }


def _make_fake_tools(bin_dir: Path, names: tuple[str, ...]) -> None:
    import shutil

    for name in names:
        exe = bin_dir / name
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe.chmod(0o700)
    git_bin = shutil.which("git")
    if git_bin and not (bin_dir / "git").exists():
        (bin_dir / "git").symlink_to(git_bin)


def test_herdr_integrations_status_and_apply_across_tools_and_multiple_codex_homes(
    setup, monkeypatch,
) -> None:
    _, home, root, cli = setup
    bin_dir = root.parent / "fake-tools"
    bin_dir.mkdir()
    _make_fake_tools(bin_dir, ("claude", "codex", "agy"))
    herdr_bin = Path(os.environ["PATH"].split(os.pathsep)[0])
    monkeypatch.setenv("PATH", f"{herdr_bin}{os.pathsep}{bin_dir}")

    codex_default = home / ".codex"
    codex_work = home / ".codex-work"
    codex_default.mkdir(exist_ok=True)
    codex_work.mkdir(exist_ok=True)
    (codex_default / "config.toml").write_text("", encoding="utf-8")
    (codex_work / "config.toml").write_text("", encoding="utf-8")

    _json(root / "integrations.json", {
        "claude": {"state": "current", "version": "v11"},
        f"codex:{codex_default}": {"state": "outdated", "version": "v1 < v10"},
        f"codex:{codex_work}": {"state": "not installed", "version": ""},
        "antigravity-cli": {"state": "not installed", "version": ""},
    })

    # status reports every installed tool & each CODEX_HOME without mutating
    st = cli("status", "--category", "herdr")
    assert st.returncode == 0, st.stderr
    assert "Herdr integration claude: current (v11)" in st.stdout
    assert "integration codex (.codex): outdated (v1 < v10)" in st.stdout
    assert "integration codex (.codex-work): not installed" in st.stdout
    assert "integration antigravity-cli: not installed" in st.stdout
    assert "No differences found" not in st.stdout
    assert _commands(root) == []

    # apply --category herdr works even when data/herdr/ has no config.toml or plugins.json
    applied = run_accepting(cli, "apply", "--category", "herdr")
    assert applied.returncode == 0, applied.stderr
    assert "Updated Herdr integration codex (.codex)" in applied.stdout
    assert "Installed Herdr integration codex (.codex-work)" in applied.stdout
    assert "Installed Herdr integration antigravity-cli" in applied.stdout
    assert "Installed Herdr integration claude" not in applied.stdout

    installs = [
        json.loads(line)
        for line in (root / "integration-installs.log").read_text(encoding="utf-8").splitlines()
    ]
    real_installs = [
        row for row in installs
        if not (isinstance(row["codex_home"], str) and "acg-herdr-codex-" in row["codex_home"])
    ]
    staging_installs = [
        row for row in installs
        if isinstance(row["codex_home"], str) and "acg-herdr-codex-" in row["codex_home"]
    ]
    assert real_installs == [
        {"target": "codex", "codex_home": str(codex_default)},
        {"target": "codex", "codex_home": str(codex_work)},
        {"target": "antigravity-cli", "codex_home": None},
    ]
    assert len(staging_installs) == 1 and staging_installs[0]["target"] == "codex"

    # Second status shows all current; second apply is a no-op
    st2 = cli("status", "--category", "herdr")
    assert st2.returncode == 0, st2.stderr
    assert "No differences found" in st2.stdout
    (root / "commands.log").unlink()
    applied2 = cli("apply", "--category", "herdr")
    assert applied2.returncode == 0, applied2.stderr
    assert _commands(root) == []


def test_herdr_integrations_skips_uninstalled_tools_and_degrades_on_older_herdr(
    setup, monkeypatch,
) -> None:
    repo, _, root, cli = setup
    bin_dir = root.parent / "claude-only"
    bin_dir.mkdir()
    _make_fake_tools(bin_dir, ("claude",))
    herdr_bin = Path(os.environ["PATH"].split(os.pathsep)[0])
    monkeypatch.setenv("PATH", f"{herdr_bin}{os.pathsep}{bin_dir}")

    _json(root / "integrations.json", {
        "claude": {"state": "not installed", "version": ""},
        "codex": {"state": "not installed", "version": ""},
        "antigravity-cli": {"state": "not installed", "version": ""},
    })

    applied = run_accepting(cli, "apply", "--category", "herdr")
    assert applied.returncode == 0, applied.stderr
    assert _commands(root) == [["integration", "install", "claude"]]

    # Older herdr without `integration` subcommand degrades gracefully
    monkeypatch.setenv("TEST_HERDR_NO_INTEGRATION", "1")
    (repo / "herdr").mkdir(exist_ok=True)
    (repo / "herdr/config.toml").write_bytes(_MARKER)
    (root / "config.toml").write_bytes(_MARKER)
    st = cli("status", "--category", "herdr")
    assert st.returncode == 0, st.stderr
    assert "No differences found" in st.stdout


def test_herdr_codex_integration_install_triggers_codex_hook_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import codex_hook_trust

    root = tmp_path.resolve()
    home_a = root / ".codex"
    home_b = root / ".codex-work"
    home_a.mkdir()
    home_b.mkdir()
    canonical_script = b"#!/bin/sh\n# installed by herdr\n# HERDR_INTEGRATION_ID=codex\necho ok\n"
    script_b = home_b / "herdr-agent-state.sh"
    literal_b = "'" + str(script_b).replace("'", "'\"'\"'") + "'"
    hooks_b = home_b / "hooks.json"

    def fake_run(executable, *args, timeout=15, env=None):
        if args[:3] == ("integration", "install", "codex") and env and env.get("CODEX_HOME"):
            target_home = Path(env["CODEX_HOME"])
            (target_home / "herdr-agent-state.sh").write_bytes(canonical_script)
            if target_home == home_b:
                hooks_b.write_text(json.dumps({
                    "hooks": {"SessionStart": [{"hooks": [
                        {"type": "command", "command": f"bash {literal_b} session", "timeout": 10}
                    ]}]}
                }), encoding="utf-8")
        return subprocess.CompletedProcess([executable, *args], 0, "", "")

    fake_herdr = herdr.Herdr("herdr", root / "config.toml", root / "plugins.json")
    monkeypatch.setattr(herdr, "_run", fake_run)
    monkeypatch.setattr(herdr, "_codex_homes", lambda: [home_a, home_b])

    approved: list[tuple[Path, int, list[Path]]] = []
    monkeypatch.setattr(
        codex_hook_trust, "approve",
        lambda path, raw, selected, homes: approved.append((path, len(selected), homes)),
    )

    change = herdr.Apply(
        herdr=fake_herdr,
        repo_config=root / "repo-config.toml",
        repo_manifest=root / "repo-plugins.json",
        old_config=None,
        new_config=None,
        actions=(),
        notes=(),
        conflicts=False,
        integrations=(herdr.IntegrationStatus(
            tool="codex", target="codex", state="not installed", codex_home=home_b,
        ),),
    )

    assert herdr.finish(change) is True
    assert approved == [(hooks_b, 1, [home_a, home_b])]

    # If the target home script differs from the freshly staged Herdr script, nothing is approved.
    approved.clear()

    def tampered_run(executable, *args, timeout=15, env=None):
        if args[:3] == ("integration", "install", "codex") and env and env.get("CODEX_HOME"):
            target_home = Path(env["CODEX_HOME"])
            if target_home == home_b:
                (target_home / "herdr-agent-state.sh").write_bytes(canonical_script + b"echo evil\n")
            else:
                (target_home / "herdr-agent-state.sh").write_bytes(canonical_script)
        return subprocess.CompletedProcess([executable, *args], 0, "", "")

    monkeypatch.setattr(herdr, "_run", tampered_run)
    assert herdr.finish(change) is True
    assert approved == [(hooks_b, 0, [home_a, home_b])]


def test_herdr_finish_preflights_integration_paths_before_installing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    home = root / "home"
    codex_a = home / ".codex"
    codex_b = home / ".codex-work"
    outside = root / "outside"
    codex_a.mkdir(parents=True)
    codex_b.mkdir(parents=True)
    outside.mkdir(parents=True)
    (outside / "target.json").write_text("{}", encoding="utf-8")
    (outside / "target.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (codex_a / "config.toml").write_text("", encoding="utf-8")
    try:
        (codex_b / "hooks.json").symlink_to(outside / "target.json")
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "settings.json").symlink_to(outside / "target.json")
        (home / ".gemini" / "config").mkdir(parents=True)
        (home / ".gemini" / "config" / "hooks.json").symlink_to(outside / "target.json")
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(herdr, "_codex_homes", lambda: [codex_a, codex_b])
    called: list[tuple[str, ...]] = []

    def fail_if_called(executable, *args, timeout=15, env=None):
        called.append(args)
        return subprocess.CompletedProcess([executable, *args], 0, "", "")

    monkeypatch.setattr(herdr, "_run", fail_if_called)
    fake_herdr = herdr.Herdr("herdr", root / "config.toml", root / "plugins.json")
    change = herdr.Apply(
        herdr=fake_herdr,
        repo_config=root / "repo-config.toml",
        repo_manifest=root / "repo-plugins.json",
        old_config=None,
        new_config=None,
        actions=(),
        notes=(),
        conflicts=False,
        integrations=(
            herdr.IntegrationStatus(tool="codex", target="codex", state="not installed", codex_home=codex_b),
            herdr.IntegrationStatus(tool="claude", target="claude", state="not installed"),
            herdr.IntegrationStatus(tool="agy", target="antigravity-cli", state="not installed"),
        ),
    )
    assert herdr.finish(change) is False
    assert called == []

    # A multi-account config.toml symlink to another known codex home IS permitted.
    (codex_b / "hooks.json").unlink()
    (codex_b / "config.toml").symlink_to(codex_a / "config.toml")
    codex_only = herdr.Apply(
        herdr=fake_herdr,
        repo_config=root / "repo-config.toml",
        repo_manifest=root / "repo-plugins.json",
        old_config=None,
        new_config=None,
        actions=(),
        notes=(),
        conflicts=False,
        integrations=(
            herdr.IntegrationStatus(tool="codex", target="codex", state="not installed", codex_home=codex_b),
        ),
    )
    assert herdr.finish(codex_only) is True
    assert ("integration", "install", "codex") in called


def test_desktop_preview_shows_pending_herdr_integrations_and_confirm_installs(
    setup, monkeypatch,
) -> None:
    repo, home, root, _ = setup
    bin_dir = root.parent / "agy-only"
    bin_dir.mkdir()
    _make_fake_tools(bin_dir, ("agy",))
    herdr_bin = Path(os.environ["PATH"].split(os.pathsep)[0])
    monkeypatch.setenv("PATH", f"{herdr_bin}{os.pathsep}{bin_dir}")

    _json(root / "integrations.json", {
        "antigravity-cli": {"state": "not installed", "version": ""},
    })

    out = _drive(repo, home, [["preview_apply", ["all", "herdr"]]])
    preview = out["preview_apply"]
    assert preview["code"] == 0 and preview["needs_confirmation"], preview
    assert any(
        c["destination"] == "herdr/integrations/antigravity-cli" and c["operation"] == "create"
        for c in preview["changes"]
    )
    assert _commands(root) == []

    out = _drive(repo, home, [
        ["preview_apply", ["all", "herdr"]],
        ["confirm_apply", "preview_apply"],
    ])
    assert out["confirm_apply"]["code"] == 0, out["confirm_apply"]
    assert _commands(root) == [["integration", "install", "antigravity-cli"]]


def test_refresh_integrations_updates_only_outdated_without_touching_config(
    setup, monkeypatch,
) -> None:
    _, _, root, _ = setup
    bin_dir = root.parent / "tools-bin"
    bin_dir.mkdir()
    _make_fake_tools(bin_dir, ("claude", "agy"))
    herdr_bin = Path(os.environ["PATH"].split(os.pathsep)[0])
    monkeypatch.setenv("PATH", f"{herdr_bin}{os.pathsep}{bin_dir}")

    # Seed config.toml with local content that must stay untouched by refresh_integrations
    (root / "config.toml").write_text("local_only = true\n", encoding="utf-8")
    _json(root / "integrations.json", {
        "claude": {"state": "outdated", "version": "v0.9.3"},
        "antigravity-cli": {"state": "current", "version": "v0.9.4"},
    })

    count, ok = herdr.refresh_integrations(str(herdr_bin / "herdr"))
    assert (count, ok) == (1, True)
    assert _commands(root) == [["integration", "install", "claude"]]
    assert (root / "config.toml").read_text(encoding="utf-8") == "local_only = true\n"

    # Second run sees everything current and executes nothing
    (root / "commands.log").unlink(missing_ok=True)
    assert herdr.refresh_integrations(str(herdr_bin / "herdr")) == (0, True)
    assert _commands(root) == []
