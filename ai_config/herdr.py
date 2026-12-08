"""Synchronize Herdr settings without copying its installation or runtime state."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from . import paths
from .console import log_info, log_success, log_warn
from .safety import SECRET_PATTERN, assert_safe_write_target
from .subproc import UTF8

CONFIG = "config.toml"
MANIFEST = "plugins.json"
_ID = re.compile(r"[A-Za-z0-9_.:][A-Za-z0-9_.:-]*")
_GITHUB_SEGMENT = re.compile(r"[A-Za-z0-9_.-]+")
_REF = re.compile(r"[^\x00-\x20\x7f~^:?*\[\\]+")
_PLATFORMS = {"linux", "macos", "windows"}


@dataclass(frozen=True)
class Plugin:
    id: str
    source: str
    ref: str | None
    enabled: bool
    platforms: tuple[str, ...] | None

    def supports_current_os(self) -> bool:
        os_name = {"darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform)
        return self.platforms is None or os_name in self.platforms


@dataclass(frozen=True)
class PluginAction:
    plugin: Plugin
    install: bool


@dataclass(frozen=True)
class Herdr:
    executable: str
    config: Path
    registry: Path

    def run(self, *args: str, timeout: int = 15, env=None) -> subprocess.CompletedProcess[str]:
        return _run(self.executable, *args, timeout=timeout, env=env)


def _run(executable: str, *args: str, timeout: int = 15, env=None):
    return subprocess.run(
        [executable, *args], **UTF8, stdin=subprocess.DEVNULL,
        capture_output=True, timeout=timeout, check=False, env=env,
    )


@dataclass(frozen=True)
class Apply:
    herdr: Herdr
    repo_config: Path
    repo_manifest: Path
    old_config: bytes | None
    new_config: bytes | None
    actions: tuple[PluginAction, ...]
    notes: tuple[str, ...]
    conflicts: bool

    @property
    def writes_config(self) -> bool:
        return self.new_config is not None and self.old_config != self.new_config


def discover() -> Herdr | None:
    executable = shutil.which("herdr")
    if executable is None:
        return None
    executable = os.path.abspath(executable)
    # The override changes only config.toml. Discover the registry's directory
    # from the default path on this platform.
    env = os.environ.copy()
    override = env.pop("HERDR_CONFIG_PATH", None)
    result = _run(executable, "--help", env=env)
    match = re.search(r"^Config:[ \t]+([^\r\n]+)", result.stdout, re.MULTILINE)
    if not match or result.returncode:
        raise ValueError("Could not find the Herdr configuration path in herdr --help")
    default = Path(match[1].strip())
    config = Path(override) if (override and override.strip()) else default
    if ".." in config.parts or ".." in default.parts:
        raise ValueError("Refusing a Herdr path containing '..'")
    config = config.absolute()
    registry = default.absolute().with_name(MANIFEST)
    if config == registry:
        raise ValueError("Herdr config path overlaps the plugin registry")
    return Herdr(executable, config, registry)


def repo_files() -> tuple[Path, Path]:
    root = paths.SCRIPT_DIR / "herdr"
    return root / CONFIG, root / MANIFEST


def _plain_file(path: Path) -> None:
    assert_safe_write_target(path)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        raise ValueError(f"Expected a regular Herdr file: {path}")


def _read(path: Path) -> bytes | None:
    _plain_file(path)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def read_config(path: Path) -> bytes | None:
    content = _read(path)
    if content is not None and SECRET_PATTERN.search(content):
        raise ValueError(f"Potential credentials in Herdr config: {path}")
    return content


def _write(path: Path, content: bytes) -> None:
    _plain_file(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".acg-herdr-", delete=False) as out:
            temporary = Path(out.name)
            out.write(content)
        _plain_file(path)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _rows(path: Path) -> list[dict]:
    content = _read(path)
    if content is None:
        return []
    try:
        rows = json.loads(content)
    except ValueError:
        raise ValueError(f"Invalid Herdr plugin JSON: {path}") from None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"Expected a Herdr plugin list: {path}")
    return rows


def _plugin(plugin_id, source, ref, enabled, platforms) -> Plugin:
    if not _is_github_source(source):
        raise ValueError(f"Invalid GitHub source for Herdr plugin {plugin_id}")
    if ref is not None and (
        not isinstance(ref, str) or not _REF.fullmatch(ref)
        or ref.startswith(("-", "/")) or ref.endswith(("/", "."))
        or ".." in ref or "@{" in ref or "//" in ref or ref == "@"
        or any(part.startswith(".") or part.endswith(".lock") for part in ref.split("/"))
    ):
        raise ValueError(f"Invalid ref for Herdr plugin {plugin_id}")
    if platforms is not None and (
        not isinstance(platforms, list)
        or any(not isinstance(name, str) or name not in _PLATFORMS for name in platforms)
    ):
        raise ValueError(f"Invalid platforms for Herdr plugin {plugin_id}")
    if enabled is not True and enabled is not False:
        raise ValueError(f"Invalid enabled state for Herdr plugin {plugin_id}")
    return Plugin(
        plugin_id, source, ref, enabled,
        tuple(sorted(set(platforms))) if platforms is not None else None,
    )


def _is_github_source(source: object) -> bool:
    if not isinstance(source, str) or not source.startswith("github:"):
        return False
    parts = source.removeprefix("github:").split("/")
    return (
        len(parts) >= 2
        and not parts[0].startswith("-")
        and all(_GITHUB_SEGMENT.fullmatch(part) for part in parts[:2])
        and all(part not in ("", ".", "..") and part.isprintable() for part in parts)
        and all(":" not in part and "\\" not in part for part in parts[2:])
    )


def _id(value) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value) or value in (".", ".."):
        raise ValueError("Invalid Herdr plugin ID")
    return value


def read_manifest(path: Path) -> dict[str, Plugin]:
    entries = {}
    for row in _rows(path):
        name = _id(row.get("id"))
        if name in entries:
            raise ValueError(f"Duplicate Herdr plugin: {name}")
        entries[name] = _plugin(
            name, row.get("source"), row.get("ref"), row.get("enabled"), row.get("platforms")
        )
    return entries


def read_registry(path: Path) -> dict[str, Plugin | None]:
    entries = {}
    for row in _rows(path):
        name = _id(row.get("plugin_id", row.get("id")))
        if name in entries:
            raise ValueError(f"Duplicate Herdr plugin: {name}")
        source = row.get("source")
        if not isinstance(source, dict) or source.get("kind") != "github":
            entries[name] = None
            continue
        owner, repo, subdir = (source.get(key) for key in ("owner", "repo", "subdir"))
        if not all(isinstance(value, str) and "/" not in value for value in (owner, repo)):
            raise ValueError(f"Invalid GitHub source for Herdr plugin {name}")
        if subdir is not None and not isinstance(subdir, str):
            raise ValueError(f"Invalid GitHub source for Herdr plugin {name}")
        shorthand = f"{owner}/{repo}" if subdir is None else f"{owner}/{repo}/{subdir}"
        entries[name] = _plugin(
            name, f"github:{shorthand}", source.get("requested_ref"),
            row.get("enabled"), row.get("platforms"),
        )
    return entries


def manifest_text(entries: dict[str, Plugin]) -> str:
    rows = [{key: value for key, value in asdict(entries[name]).items()
             if key != "platforms" or value is not None} for name in sorted(entries)]
    return json.dumps(rows, indent=2) + "\n"


def gather() -> None:
    herdr = discover()
    if herdr is None:
        return
    config_path, manifest_path = repo_files()
    config = read_config(herdr.config)
    live = read_registry(herdr.registry)
    if config is None and not herdr.registry.is_file():
        return
    old_config = read_config(config_path)
    saved = read_manifest(manifest_path)
    entries = {
        name: plugin for name, plugin in saved.items() if not plugin.supports_current_os()
    }
    for name, plugin in live.items():
        if plugin is None:
            log_warn(f"Herdr plugin {name}: skipping non-GitHub source")
        else:
            entries[name] = plugin
    content = manifest_text(entries).encode("utf-8")
    if config is not None and config != old_config:
        _write(config_path, config)
    if (herdr.registry.is_file() or not manifest_path.exists()) and content != _read(manifest_path):
        _write(manifest_path, content)
    log_success("Gathered Herdr settings")


def plan() -> Apply | None:
    config_path, manifest_path = repo_files()
    if not (os.path.lexists(config_path) or os.path.lexists(manifest_path)):
        return None
    herdr = discover()
    if herdr is None:
        return None
    new_config = read_config(config_path)
    old_config = read_config(herdr.config) if new_config is not None else None
    desired = read_manifest(manifest_path)
    installed = read_registry(herdr.registry) if desired or manifest_path.is_file() else {}
    notes = [
        f"Herdr plugin {name}: only on this machine"
        for name in sorted(installed.keys() - desired)
    ]
    actions = []
    conflicts = False
    for name, plugin in sorted(desired.items()):
        if not plugin.supports_current_os():
            notes.append(f"Herdr plugin {name}: skipped on this platform")
            continue
        local = installed.get(name)
        if name not in installed:
            actions.append(PluginAction(plugin, install=True))
        elif local is None or local.source != plugin.source:
            notes.append(f"Herdr plugin {name}: local source differs")
            conflicts = True
        else:
            if local.ref != plugin.ref:
                notes.append(f"Herdr plugin {name}: retaining existing installation with a different ref")
            if local.enabled != plugin.enabled:
                actions.append(PluginAction(plugin, install=False))
    return Apply(herdr, config_path, manifest_path, old_config, new_config,
                 tuple(actions), tuple(notes), conflicts)


def write_config(change: Apply) -> None:
    if not change.writes_config:
        return
    if read_config(change.herdr.config) != change.old_config:
        raise RuntimeError("Herdr config changed while applying")
    assert change.new_config is not None
    _write(change.herdr.config, change.new_config)
    log_success("Applied Herdr config.toml")


def _run_action(herdr: Herdr, description: str, *args: str, timeout: int = 15) -> bool:
    try:
        result = herdr.run(*args, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        log_warn(f"Herdr {description} failed ({type(exc).__name__})")
        return False
    if result.returncode:
        log_warn(f"Herdr {description} failed (exit {result.returncode})")
        return False
    return True


def finish(change: Apply) -> bool:
    for note in change.notes:
        log_info(note)
    if change.writes_config:
        try:
            result = change.herdr.run("status", "server", "--json")
            status = json.loads(result.stdout) if not result.returncode else None
            if not isinstance(status, dict) or not isinstance(status.get("running"), bool):
                log_warn("Could not check whether the Herdr server is running")
            elif status["running"]:
                _run_action(change.herdr, "config reload", "server", "reload-config")
        except (OSError, ValueError, subprocess.SubprocessError):
            log_warn("Could not check whether the Herdr server is running")
    ok = not change.conflicts
    for action in change.actions:
        plugin = action.plugin
        # A plugin can have been installed while the file changes were applied.
        # Check again before executing a command that can replace an installation.
        installed = read_registry(change.herdr.registry)
        if action.install and plugin.id not in installed:
            args = ["plugin", "install", plugin.source.removeprefix("github:"), "--yes"]
            if plugin.ref is not None:
                args.extend(("--ref", plugin.ref))
            if not _run_action(change.herdr, f"plugin {plugin.id} install", *args, timeout=300):
                ok = False
                continue
            log_success(f"Installed Herdr plugin {plugin.id}")
            installed = read_registry(change.herdr.registry)
        local = installed.get(plugin.id)
        if (
            local is None or local.source != plugin.source
            or (action.install and local.ref != plugin.ref)
        ):
            log_warn(f"Herdr plugin {plugin.id}: expected installation is unavailable")
            ok = False
            continue
        if local.enabled != plugin.enabled:
            verb = "enable" if plugin.enabled else "disable"
            if _run_action(change.herdr, f"plugin {plugin.id} {verb}", "plugin", verb, "--", plugin.id):
                log_success(f"Herdr plugin {plugin.id}: {verb}d")
            else:
                log_info("Herdr plugin enable/disable requires a running Herdr server")
                ok = False
    return ok
