"""Synchronize Herdr settings without copying its installation or runtime state."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from . import memory_paths, paths
from .console import log_info, log_success, log_warn
from .safety import SECRET_PATTERN
from .subproc import UTF8

CONFIG = "config.toml"
MANIFEST = "plugins.json"
_ID = re.compile(r"[A-Za-z0-9_.:][A-Za-z0-9_.:-]*")
_GITHUB_SEGMENT = re.compile(r"[A-Za-z0-9_.-]+")
_REF = re.compile(r"[^\x00-\x20\x7f~^:?*\[\\]+")
_PLATFORMS = {"linux", "macos", "windows"}
INTEGRATION_TARGETS: tuple[tuple[str, str], ...] = (
    ("claude", "claude"),
    ("codex", "codex"),
    ("agy", "antigravity-cli"),
)
_HERDR_INTEGRATION_SCRIPTS = ("herdr-agent-state.sh", "herdr-agent-state.ps1")
_INTEGRATION_LINE = re.compile(
    r"^(?P<id>[a-z0-9-]+)(?:\s+\([^)]+\))?:\s+"
    r"(?P<state>not installed|current|outdated)"
    r"(?:\s+\((?P<version>v\d[^)]*)\))?"
    r"(?:\s+\((?P<path>.+)\))?\s*$"
)


@dataclass(frozen=True)
class IntegrationStatus:
    tool: str
    target: str
    state: str
    version: str = ""
    path: str = ""
    codex_home: Path | None = None

    @property
    def needs_install(self) -> bool:
        return self.state in ("not installed", "outdated")

    @property
    def label(self) -> str:
        if self.codex_home is not None:
            return f"{self.target} ({self.codex_home.name})"
        return self.target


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


def _run(executable: str, *args: str, timeout: float = 15, env=None):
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
    integrations: tuple[IntegrationStatus, ...] = ()

    @property
    def writes_config(self) -> bool:
        return self.new_config is not None and self.old_config != self.new_config


def discover(executable: "str | None" = None, *, timeout: float = 15) -> Herdr | None:
    if executable is None:
        executable = shutil.which("herdr")
    elif not Path(executable).is_file():
        executable = shutil.which(executable)
    if executable is None:
        return None
    executable = os.path.abspath(executable)
    # The override changes only config.toml. Discover the registry's directory
    # from the default path on this platform.
    env = os.environ.copy()
    override = env.pop("HERDR_CONFIG_PATH", None)
    result = _run(executable, "--help", env=env, timeout=timeout)
    match = re.search(r"^Config:[ \t]+([^\r\n]+)", result.stdout, re.MULTILINE)
    if not match or result.returncode:
        raise ValueError("Could not find the Herdr configuration path in herdr --help")
    default = Path(match[1].strip())
    if override and override.strip():
        raw_override = Path(override.strip())
        if ".." in raw_override.parts:
            raise ValueError("Refusing a Herdr path containing '..'")
        config = raw_override.expanduser()
    else:
        config = default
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
    memory_paths.assert_plain_path(path, directory=False)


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


def _installed_tools() -> list[str]:
    from . import claude_plugin

    detectors = {
        "claude": claude_plugin.claude_binary,
        "codex": claude_plugin.codex_binary,
        "agy": claude_plugin.agy_binary,
    }
    return [tool for tool, _target in INTEGRATION_TARGETS if detectors[tool]() is not None]


def _codex_homes() -> list[Path]:
    from . import remember_hosts

    return remember_hosts.codex_homes()


def _integration_env(codex_home: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("CODEX_HOME", None)
    if codex_home is not None:
        env["CODEX_HOME"] = str(codex_home)
    return env


def parse_integration_status(output: str) -> dict[str, tuple[str, str, str]]:
    """Parse `herdr integration status` stdout into `{target: (state, version, path)}`."""
    parsed: dict[str, tuple[str, str, str]] = {}
    for line in output.splitlines():
        match = _INTEGRATION_LINE.match(line.strip())
        if not match:
            continue
        parsed[match.group("id")] = (
            match.group("state"),
            (match.group("version") or "").strip(),
            (match.group("path") or "").strip(),
        )
    return parsed


def _query_integration_status(
    herdr: Herdr, *, codex_home: Path | None = None,
) -> dict[str, tuple[str, str, str]] | None:
    try:
        result = herdr.run(
            "integration", "status", timeout=15, env=_integration_env(codex_home),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    return parse_integration_status(result.stdout)


def integration_statuses(herdr: Herdr) -> list[IntegrationStatus]:
    """Read-only Herdr integration status for installed tools (and every local CODEX_HOME)."""
    installed = set(_installed_tools())
    if not installed:
        return []
    base = _query_integration_status(herdr)
    if base is None:
        return []
    statuses: list[IntegrationStatus] = []
    for tool, target in INTEGRATION_TARGETS:
        if tool not in installed:
            continue
        if tool == "codex":
            for home in _codex_homes():
                per_home = _query_integration_status(herdr, codex_home=home)
                if per_home is None or target not in per_home:
                    continue
                state, version, path = per_home[target]
                statuses.append(IntegrationStatus(
                    tool=tool, target=target, state=state,
                    version=version, path=path, codex_home=home,
                ))
            continue
        if target not in base:
            continue
        state, version, path = base[target]
        statuses.append(IntegrationStatus(
            tool=tool, target=target, state=state, version=version, path=path,
        ))
    return statuses


def _user_home() -> Path:
    if os.name != "nt" and os.environ.get("HOME"):
        return Path(os.environ["HOME"])
    return Path.home()


def _preflight_integration(item: IntegrationStatus, all_codex_homes: list[Path]) -> None:
    from . import codex_hook_trust

    if item.path:
        reported = Path(item.path)
        if ".." in reported.parts:
            raise ValueError(f"Refusing Herdr integration path containing '..': {item.path}")
        memory_paths.assert_plain_path(reported, directory=False)
    if item.tool == "codex":
        if item.codex_home is None:
            raise ValueError("Missing Codex home for Herdr codex integration")
        home = item.codex_home.absolute()
        memory_paths.assert_plain_path(home, directory=True)
        memory_paths.assert_plain_path(home / "hooks.json", directory=False)
        for script_name in _HERDR_INTEGRATION_SCRIPTS:
            memory_paths.assert_plain_path(home / script_name, directory=False)
        allowed_configs = [path.absolute() / "config.toml" for path in all_codex_homes]
        if home / "config.toml" not in allowed_configs:
            allowed_configs.append(home / "config.toml")
        codex_hook_trust._config_target(home, allowed_configs)
    elif item.tool == "claude":
        claude_home = _user_home() / ".claude"
        memory_paths.assert_plain_path(claude_home, directory=True)
        memory_paths.assert_plain_path(claude_home / "settings.json", directory=False)
        memory_paths.assert_plain_path(claude_home / "hooks", directory=True)
        for script_name in _HERDR_INTEGRATION_SCRIPTS:
            memory_paths.assert_plain_path(claude_home / "hooks" / script_name, directory=False)
    elif item.tool == "agy":
        agy_config = _user_home() / ".gemini" / "config"
        memory_paths.assert_plain_path(agy_config, directory=True)
        memory_paths.assert_plain_path(agy_config / "hooks.json", directory=False)
        memory_paths.assert_plain_path(agy_config / "hooks", directory=True)
        for script_name in _HERDR_INTEGRATION_SCRIPTS:
            memory_paths.assert_plain_path(agy_config / "hooks" / script_name, directory=False)


def _stage_codex_integration_scripts(herdr: Herdr) -> dict[str, bytes]:
    """Run `herdr integration install codex` in a clean temp dir to capture exact script bytes."""
    with tempfile.TemporaryDirectory(prefix="acg-herdr-codex-") as directory:
        staging = Path(directory).resolve()
        env = _integration_env(staging)
        env["HOME"] = str(staging)
        env["USERPROFILE"] = str(staging)
        try:
            result = herdr.run("integration", "install", "codex", timeout=60, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            log_warn(f"無法驗證 Herdr Codex integration 腳本內容 ({type(exc).__name__})")
            return {}
        if result.returncode:
            log_warn(f"無法驗證 Herdr Codex integration 腳本內容 (exit {result.returncode})")
            return {}
        scripts: dict[str, bytes] = {}
        for name in _HERDR_INTEGRATION_SCRIPTS:
            candidate = staging / name
            if not os.path.lexists(candidate):
                continue
            memory_paths.assert_plain_path(candidate, directory=False)
            scripts[name] = candidate.read_bytes()
        return scripts


def _approve_codex_integrations(herdr: Herdr, updated_homes: list[Path]) -> None:
    """Trust freshly installed/updated Herdr integration hooks in each affected Codex home."""
    from . import codex_hook_trust

    staged = _stage_codex_integration_scripts(herdr)
    if not staged:
        log_warn("無法取得 Herdr Codex integration 腳本基準內容，略過自動信任")
        return
    all_homes = _codex_homes()
    for home in updated_homes:
        hooks_path = home / "hooks.json"
        if not hooks_path.is_file():
            continue
        try:
            memory_paths.assert_plain_path(hooks_path, directory=False)
            raw = hooks_path.read_bytes()
            document = json.loads(raw)
            if not isinstance(document, dict):
                raise TypeError("hooks.json 格式不正確")
            expected_scripts = {home.absolute() / name: content for name, content in staged.items()}
            selected = codex_hook_trust.candidates(
                home.absolute(), document, {}, herdr_scripts=expected_scripts,
            )
            codex_hook_trust.approve(hooks_path, raw, selected, all_homes)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            log_warn(f"Codex ({home.name}) 無法自動信任 Herdr integration hook:{exc}")


def plan() -> Apply | None:
    config_path, manifest_path = repo_files()
    has_repo_files = os.path.lexists(config_path) or os.path.lexists(manifest_path)
    herdr = discover()
    if herdr is None:
        return None
    pending_integrations = tuple(
        item for item in integration_statuses(herdr) if item.needs_install
    )
    if not has_repo_files and not pending_integrations:
        return None
    new_config = read_config(config_path) if has_repo_files else None
    old_config = read_config(herdr.config) if new_config is not None else None
    desired = read_manifest(manifest_path) if has_repo_files else {}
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
                 tuple(actions), tuple(notes), conflicts, pending_integrations)


def write_config(change: Apply) -> None:
    if not change.writes_config:
        return
    if read_config(change.herdr.config) != change.old_config:
        raise RuntimeError("Herdr config changed while applying")
    assert change.new_config is not None
    _write(change.herdr.config, change.new_config)
    log_success("Applied Herdr config.toml")


def _run_action(
    herdr: Herdr, description: str, *args: str, timeout: int = 15, env=None,
) -> bool:
    try:
        result = herdr.run(*args, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        log_warn(f"Herdr {description} failed ({type(exc).__name__})")
        return False
    if result.returncode:
        detail = (result.stderr or "").strip().splitlines()
        hint = f": {detail[-1][:160]}" if detail else ""
        log_warn(f"Herdr {description} failed (exit {result.returncode}){hint}")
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
    if not _apply_integrations(change.herdr, change.integrations):
        ok = False
    return ok


def _apply_integrations(herdr: Herdr, integrations: tuple[IntegrationStatus, ...]) -> bool:
    ok = True
    all_codex_homes = _codex_homes() if any(item.tool == "codex" for item in integrations) else []
    codex_updated: list[Path] = []
    for item in integrations:
        try:
            _preflight_integration(item, all_codex_homes)
        except (OSError, RuntimeError, ValueError) as exc:
            log_warn(f"Herdr integration {item.label} skipped: {exc}")
            ok = False
            continue
        env = _integration_env(item.codex_home)
        if _run_action(
            herdr, f"integration {item.label} install",
            "integration", "install", item.target, timeout=60, env=env,
        ):
            verb = "Updated" if item.state == "outdated" else "Installed"
            log_success(f"{verb} Herdr integration {item.label}")
            if item.tool == "codex" and item.codex_home is not None:
                codex_updated.append(item.codex_home)
        else:
            ok = False
    if codex_updated:
        _approve_codex_integrations(herdr, codex_updated)
    return ok


def refresh_integrations(binary: "str | None" = None) -> tuple[int, bool]:
    """Install or update outdated Herdr agent integrations for installed tools.

    Returns `(count, ok)` where `count` is how many pending integrations were
    attempted. Touches only agent integrations, never `config.toml` or plugins.
    """
    try:
        herdr = discover(binary)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log_warn(f"Herdr integration refresh skipped: {exc}")
        return 0, False
    if herdr is None:
        return 0, True
    pending = tuple(item for item in integration_statuses(herdr) if item.needs_install)
    if not pending:
        return 0, True
    return len(pending), _apply_integrations(herdr, pending)
