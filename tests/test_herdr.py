"""Herdr sync entry points use only fixture files and a stub executable."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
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
with (root / "commands.log").open("a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if args == ["status", "server", "--json"]:
    print(json.dumps({"running": os.environ.get("TEST_HERDR_DOWN") != "1"}))
elif args == ["server", "reload-config"]:
    sys.exit(int(os.environ.get("TEST_HERDR_RELOAD_EXIT", "0")))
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

    result = cli("apply", "all")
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
    result = cli("apply", "--category", "herdr")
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

    def run(executable, *args, env):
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


def test_herdr_rejects_option_like_plugin_ids() -> None:
    for bad in ("-x", "--help", "--version", ".", "..", ""):
        with pytest.raises(ValueError, match="Invalid Herdr plugin ID"):
            herdr._id(bad)
    assert herdr._id("my-plugin_1.0:a") == "my-plugin_1.0:a"


def test_herdr_plain_file_allows_symlinked_config_home_but_rejects_herdr_links(
    tmp_path: Path,
) -> None:
    real_config = tmp_path / "dotfiles-config"
    (real_config / "herdr").mkdir(parents=True)
    cfg = real_config / "herdr" / "config.toml"
    cfg.write_bytes(b'theme = "dark"\n')

    linked_config = tmp_path / "dot-config"
    try:
        linked_config.symlink_to(real_config, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")

    # Symlinked ~/.config ancestor is allowed; herdr's own dir and file are real.
    via_link = linked_config / "herdr" / "config.toml"
    assert herdr.read_config(via_link) == b'theme = "dark"\n'

    # Symlinked herdr/ directory itself must still be rejected.
    parent_link = tmp_path / "other" / "herdr"
    parent_link.parent.mkdir()
    parent_link.symlink_to(real_config / "herdr", target_is_directory=True)
    with pytest.raises(RuntimeError, match="reparse point"):
        herdr.read_config(parent_link / "config.toml")

    # Symlinked file itself must still be rejected.
    file_link = real_config / "herdr" / "link.toml"
    file_link.symlink_to(cfg)
    with pytest.raises(RuntimeError, match="reparse point"):
        herdr.read_config(file_link)


def test_push_scope_only_admits_the_two_herdr_files():
    files = ["herdr/config.toml", "herdr/plugins.json", "herdr/client/endpoints.json"]
    assert push_preflight._paths_outside(files, ["herdr"]) == files[2:]
