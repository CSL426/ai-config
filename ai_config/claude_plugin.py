"""Keep the /acg plugin in Claude Code, Codex, and Antigravity.

Installing acg used to leave the skill as more commands to type, so a
machine had the CLI and no /acg until someone remembered. Best effort
throughout: a machine without a given CLI, or one that refuses the install,
is reported per tool and is never an install or update failure.

On a machine that belongs to someone else, installing a user-scope plugin
changes the owner's tools. AI_CONFIG_NO_PLUGIN=1 skips the whole step.

Claude Code and Codex marketplaces are pinned to the release this acg came
from. Left on main, a tool refreshed it on start: a Windows machine ran
plugin 1.0.105 against CLI 1.0.103 for a day, and its memory skill promised
a nightly adopt that only 1.0.104 does. Pinned, /acg moves only when acg
does. Antigravity installs from a local directory of this exact version.
"""

import contextlib
import copy
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, HTTPRedirectHandler, Request, build_opener

from . import paths
from .console import log_info, log_success, log_warn
from .paths import ENTRYPOINT, NATIVE_WINDOWS
from .review import strip_extended_prefix
from .safety import is_reparse_point
from .subproc import UTF8

PLUGIN = "acg@acg"
MARKETPLACE = "acg"
OPT_OUT = "AI_CONFIG_NO_PLUGIN"
HOME = paths.HOME
_SUBPROCESS_TIMEOUT = 180
_DOWNLOAD_TIMEOUT = 60
_MAX_TARBALL_BYTES = 50 * 1024 * 1024
_MAX_DECOMPRESSED_BYTES = 100 * 1024 * 1024
_MAX_EXTRACTED_BYTES = 10 * 1024 * 1024
_MAX_EXTRACTED_FILES = 500
_MAX_ARCHIVE_MEMBERS = 10000
_CHUNK_SIZE = 65536
_REPO_SEGMENT = re.compile(r"[A-Za-z0-9_.-]+")
_REF_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


# --- Claude settings helpers ----------------------------------------------


def _market_source(document: dict) -> "dict | None":
    markets = document.get("extraKnownMarketplaces")
    market = markets.get(MARKETPLACE) if isinstance(markets, dict) else None
    source = market.get("source") if isinstance(market, dict) else None
    return source if isinstance(source, dict) else None


def without_release_ref(document: dict) -> dict:
    """The settings without this machine's release pin on the acg marketplace.

    Each machine pins /acg to the acg it runs. Synced, every machine's
    nightly push overwrote the others' version, and apply then made the
    next update remove and re-add the marketplace.
    """
    source = _market_source(document)
    if source is None or "ref" not in source:
        return document
    result = copy.deepcopy(document)
    copied = _market_source(result)
    assert copied is not None  # 深拷貝的結構跟 document 一樣
    del copied["ref"]
    return result


def preserve_release_ref(document: dict, target: dict) -> dict:
    """Apply the shared settings while keeping this machine's release pin."""
    result = without_release_ref(document)
    pinned, source = _market_source(target), _market_source(result)
    if pinned is None or "ref" not in pinned or source is None:
        return result
    # 資料庫改指別的 repo 時,舊的 ref 不屬於新來源
    if {k: v for k, v in pinned.items() if k != "ref"} != source:
        return result
    if result is document:
        result = copy.deepcopy(document)
    target_source = _market_source(result)
    assert target_source is not None  # 上面已確認 source 存在,深拷貝不會改變結構
    target_source["ref"] = pinned["ref"]
    return result


# --- Shared helpers -------------------------------------------------------


def _find_binary(name: str) -> "str | None":
    found = shutil.which(name)
    if found:
        return found
    executable = f"{name}.exe" if NATIVE_WINDOWS else name
    fallback = HOME / ".local" / "bin" / executable
    return str(fallback) if fallback.is_file() else None


def claude_binary() -> "str | None":
    return _find_binary("claude")


def codex_binary() -> "str | None":
    return _find_binary("codex")


def agy_binary() -> "str | None":
    return _find_binary("agy")


def _release_ref() -> "str | None":
    """The tag this version would have. Only the format is checked here.

    A packaged build always has its tag; a source checkout may carry a
    version that was never released, and install falls back for that.
    """
    from .version import current_version

    version = current_version() or ""
    return f"v{version}" if re.fullmatch(r"\d+(?:\.\d+){1,3}", version) else None


def _target_version(ref: "str | None") -> "str | None":
    return ref.lstrip("v") if ref else None


def _last_line(done: subprocess.CompletedProcess) -> str:
    lines = (done.stdout or done.stderr or "").strip().splitlines()
    return lines[-1] if lines else ""


def _error_summary(done: subprocess.CompletedProcess) -> str:
    """Pull the actual error line instead of clap Usage blocks or warnings."""
    combined = "\n".join(part for part in (done.stderr, done.stdout) if part)
    lines = [line.strip() for line in combined.splitlines() if line.strip()]
    errors = [line for line in lines if line.lower().startswith("error")]
    if errors:
        return " / ".join(errors[-2:])
    non_warnings = [line for line in lines if not line.lower().startswith("warning:")]
    if non_warnings:
        return non_warnings[-1]
    return lines[-1] if lines else ""


def _version_key(name: str) -> tuple:
    return tuple(
        (0, int(piece)) if piece.isdigit() else (1, piece)
        for piece in name.split(".")
    )


def _newest_version_dir(root: Path) -> "Path | None":
    if not root.is_dir():
        return None
    candidates = [path for path in root.iterdir() if path.is_dir()]
    if not candidates:
        return None
    return max(candidates, key=lambda path: _version_key(path.name))


def _plugin_version_in(root: Path) -> "str | None":
    for manifest in (root / ".claude-plugin" / "plugin.json", root / "plugin.json"):
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        version = data.get("version") if isinstance(data, dict) else None
        if isinstance(version, str) and version.strip():
            return version.strip()
    return None


def _is_link(path: Path) -> bool:
    return path.is_symlink() or is_reparse_point(path)


def _norm_path(path: Path) -> Path:
    return Path(os.path.normcase(strip_extended_prefix(str(path))))


def _is_within(target: Path, root: Path) -> bool:
    try:
        target_real = _norm_path(target.resolve(strict=True))
        root_real = _norm_path(root.resolve())
    except OSError:
        return False
    return target_real == root_real or root_real in target_real.parents


def _link_stays_within(path: Path, root: Path) -> bool:
    if not _is_link(path):
        return True
    return _is_within(path, root)


def _path_stays_within(path: Path, root: Path) -> bool:
    try:
        root_abs = Path(os.path.abspath(root))
        path_abs = Path(os.path.abspath(path))
        rel = path_abs.relative_to(root_abs)
    except ValueError:
        return False
    current = root_abs
    for part in rel.parts:
        current = current / part
        if not _link_stays_within(current, root):
            return False
    return _is_within(path_abs, root)


def _tree_stays_within(directory: Path, root: Path) -> bool:
    if not _is_within(directory, root):
        return False
    for current, dirs, files in os.walk(directory, followlinks=False):
        base = Path(current)
        for name in (*dirs, *files):
            entry = base / name
            if _is_link(entry) and not (_is_within(entry, directory) and _is_within(entry, root)):
                return False
    return True


# --- Claude Code ----------------------------------------------------------


def _run(claude: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [claude, "plugin", *args],
        capture_output=True, text=True, **UTF8, timeout=_SUBPROCESS_TIMEOUT, check=False,
    )


def _listed(claude: str, *args: str) -> "list | None":
    """A `--json` listing, or None when this Claude Code cannot give one."""
    done = _run(claude, *args, "--json")
    if done.returncode != 0:
        return None
    try:
        value = json.loads(done.stdout)
    except ValueError:
        return None
    return value if isinstance(value, list) else None


def _installed(claude: str) -> "bool | None":
    # 專案範圍也可能裝著一份;要看的是跟著這個使用者走的那份
    plugins = _listed(claude, "list")
    if plugins is None:
        return None
    return any(
        isinstance(p, dict) and p.get("id") == PLUGIN and p.get("scope") == "user"
        for p in plugins
    )


def _marketplace(claude: str) -> "dict | None":
    markets = _listed(claude, "marketplace", "list") or []
    return next(
        (m for m in markets if isinstance(m, dict) and m.get("name") == MARKETPLACE), None,
    )


def _update(claude: str) -> None:
    done = _run(claude, "update", PLUGIN)
    last = _last_line(done)
    if done.returncode == 0:
        log_info(f"plugin:{last}" if last else "plugin 已是最新")
    else:
        log_warn(f"plugin 沒有更新:{last or f'exit {done.returncode}'}")


def _install(claude: str, repository: str, ref: "str | None", known: bool) -> None:
    if not known:
        added = _run(claude, "marketplace", "add", f"{repository}#{ref}" if ref else repository)
        if added.returncode != 0 and ref and not getattr(sys, "frozen", False):
            # 原始碼的版本號可能還沒發布、沒有 tag,這時才退回預設分支。打包版
            # 一定有 tag,失敗多半是網路;退回的話 Claude Code 又會追到 main 前面
            added = _run(claude, "marketplace", "add", repository)
        if added.returncode != 0:
            log_warn(f"沒有裝上 /acg:{_last_line(added) or 'marketplace add 失敗'}")
            return
    done = _run(claude, "install", PLUGIN, "--scope", "user")
    if done.returncode != 0:
        log_warn(f"沒有裝上 /acg:{_last_line(done) or f'exit {done.returncode}'}")
        return
    log_success("已在 Claude Code 裝上 /acg;重開 Claude Code 後用 /acg <子指令>")


def _ensure_claude(repository: str) -> None:
    claude = claude_binary()
    if claude is None:
        return
    try:
        installed = _installed(claude)
        # 查不出來(舊版 Claude Code 沒有 --json)就照舊只更新,不冒險重裝
        if installed is None:
            _update(claude)
            return
        market = _marketplace(claude)
        ref = _release_ref()
        if market is not None and ref and market.get("ref") != ref:
            # 對同名 marketplace 再 add 不會換 ref,只能拿掉重加;拿掉會連 plugin 一起移除
            removed = _run(claude, "marketplace", "remove", MARKETPLACE)
            if removed.returncode != 0:
                # 沒拿掉就重加,ref 不會變;留著原本那份比裝到一半好
                log_warn(f"/acg 沒有改到 {ref}:{_last_line(removed) or 'marketplace remove 失敗'}")
                return
            market, installed = None, False
        if installed:
            _update(claude)
        else:
            _install(claude, repository, ref, known=market is not None)
    except (OSError, subprocess.SubprocessError) as exc:
        log_warn(f"/acg 沒有更新:{exc}")


# --- Codex ----------------------------------------------------------------


def _is_real_codex_home(path: Path) -> bool:
    if not path.is_dir():
        return False
    return (
        (path / "config.toml").is_file()
        or (path / "auth.json").is_file()
        or (path / "plugins").exists()
    )


def _is_home_codex_dir(path: Path) -> bool:
    if path.name != ".codex" and not path.name.startswith(".codex-"):
        return False
    try:
        return path.parent.resolve() == HOME.resolve()
    except OSError:
        return path.parent == HOME


def _resolved_key(path: Path) -> str:
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    return os.path.normcase(resolved)


def _codex_home_within_home(path: Path) -> bool:
    if not _link_stays_within(path, HOME):
        log_warn(f"Codex ({path.name}) 路徑指向 $HOME 以外，略過")
        return False
    for child in ("config.toml", "plugins", "auth.json"):
        if not _link_stays_within(path / child, HOME):
            log_warn(f"Codex ({path.name}) 的 {child} 指向 $HOME 以外，略過")
            return False
    return True


def _explicit_codex_home_safe(path: Path) -> bool:
    if _is_link(path) and not _is_within(path, HOME):
        log_warn(f"CODEX_HOME ({path}) 為指向 $HOME 以外的連結，略過")
        return False
    for child in ("config.toml", "plugins", "auth.json"):
        entry = path / child
        if _is_link(entry) and not (_is_within(entry, path) or _is_within(entry, HOME)):
            log_warn(f"CODEX_HOME ({path}) 的 {child} 指向外部路徑，略過")
            return False
    return True


def codex_plugin_homes() -> list[Path]:
    """Each real Codex home with its own distinct config.toml.

    Multi-account setups (~/.codex-work, ~/.codex-personal) often symlink
    their plugins/ folder to ~/.codex/plugins while keeping separate
    config.toml files. Every home with its own config.toml stays included so
    each account enables acg@acg; only aliases resolving to the exact same
    config.toml are collapsed. Real plugins/ owners are ordered before
    symlinked sharers so shared plugin files are updated once up front.
    An explicit CODEX_HOME outside ~/.codex* stays isolated to that directory.
    """
    env_home = os.environ.get("CODEX_HOME", "").strip()
    if env_home:
        explicit = Path(env_home).expanduser()
        if not _is_home_codex_dir(explicit):
            return [explicit] if _explicit_codex_home_safe(explicit) else []

    default = HOME / ".codex"
    candidates: list[Path] = []
    default_safe = _codex_home_within_home(default)
    if default_safe and _is_real_codex_home(default):
        candidates.append(default)
    candidates.extend(
        path for path in sorted(HOME.glob(".codex-*"))
        if _codex_home_within_home(path) and _is_real_codex_home(path)
    )
    if not candidates:
        return [default] if default_safe else []

    seen_cfg: dict[str, Path] = {}
    cfg_order: list[str] = []
    for home in candidates:
        cfg_path = home / "config.toml"
        key = _resolved_key(cfg_path)
        cfg_is_link = _is_link(home) or _is_link(cfg_path)
        if key not in seen_cfg:
            seen_cfg[key] = home
            cfg_order.append(key)
        else:
            kept = seen_cfg[key]
            kept_is_link = _is_link(kept) or _is_link(kept / "config.toml")
            if kept_is_link and not cfg_is_link:
                seen_cfg[key] = home

    unique_homes = [seen_cfg[key] for key in cfg_order]

    groups: dict[str, list[Path]] = {}
    group_order: list[str] = []
    for home in unique_homes:
        pkey = _resolved_key(home / "plugins")
        if pkey not in groups:
            groups[pkey] = []
            group_order.append(pkey)
        groups[pkey].append(home)

    ordered: list[Path] = []
    for pkey in group_order:
        members = groups[pkey]
        owners = [h for h in members if not (_is_link(h) or _is_link(h / "plugins"))]
        sharers = [h for h in members if _is_link(h) or _is_link(h / "plugins")]
        ordered.extend(owners)
        ordered.extend(sharers)
    return ordered


def _codex_config(home: Path) -> "dict | None":
    path = home / "config.toml"
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _codex_cached_version(home: Path) -> "str | None":
    newest = _newest_version_dir(home / "plugins" / "cache" / MARKETPLACE / MARKETPLACE)
    if newest is None:
        return None
    return _plugin_version_in(newest) or newest.name


def _help_commands(text: str) -> frozenset[str]:
    commands: set[str] = set()
    inside = False
    for line in text.splitlines():
        if line.strip() == "Commands:":
            inside = True
            continue
        if inside:
            if not line.startswith(" ") or not line.strip():
                break
            commands.add(line.split()[0])
    return frozenset(commands)


def _run_codex(codex: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [codex, "plugin", *args],
        capture_output=True, text=True, **UTF8, timeout=_SUBPROCESS_TIMEOUT,
        check=False, env=env, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _codex_plugin_commands(codex: str, env: dict[str, str]) -> frozenset[str]:
    done = _run_codex(codex, env, "--help")
    if done.returncode != 0:
        return frozenset()
    return _help_commands(done.stdout)


def _marketplace_restore_args(market: dict) -> "list[str] | None":
    source = market.get("source")
    if not isinstance(source, str) or not source.strip() or source.strip().startswith("-"):
        return None
    args = [source.strip()]
    old_ref = market.get("ref")
    if isinstance(old_ref, str) and old_ref.strip():
        if old_ref.strip().startswith("-"):
            return None
        args.extend(["--ref", old_ref.strip()])
    sparse = market.get("sparse_paths")
    if isinstance(sparse, list):
        for item in sparse:
            if not isinstance(item, str) or not item.strip() or item.strip().startswith("-"):
                return None
            args.extend(["--sparse", item.strip()])
    return args


def _restore_codex_marketplace(
    codex: str,
    env: dict[str, str],
    label: str,
    *,
    remove_current: bool,
    previous_args: "list[str] | None",
) -> None:
    if remove_current:
        removed = _run_codex(codex, env, "marketplace", "remove", MARKETPLACE)
        if removed.returncode != 0:
            log_warn(
                f"Codex ({label}) /acg 還原失敗（無法移除新 marketplace）:"
                f"{_error_summary(removed) or f'exit {removed.returncode}'}"
            )
            return
    if previous_args:
        restored = _run_codex(codex, env, "marketplace", "add", *previous_args)
        if restored.returncode != 0:
            log_warn(
                f"Codex ({label}) /acg 還原舊 marketplace 失敗:"
                f"{_error_summary(restored) or f'exit {restored.returncode}'}"
            )


@contextmanager
def _backup_codex_cache(home: Path) -> Iterator[dict[str, bool]]:
    """Snapshot the existing acg plugin cache so failed updates do not break shared plugins/."""
    state = {"restore_cache": False}
    cache = home / "plugins" / "cache" / MARKETPLACE / MARKETPLACE
    backup: Path | None = None
    if cache.is_dir() and not _is_link(cache) and _tree_stays_within(cache, cache):
        try:
            backup = Path(tempfile.mkdtemp(prefix=".acg-cache-rollback-", dir=cache.parent))
            shutil.copytree(cache, backup / "previous", symlinks=False)
        except OSError:
            if backup is not None:
                shutil.rmtree(backup, ignore_errors=True)
            backup = None
    try:
        yield state
    except BaseException:
        state["restore_cache"] = True
        raise
    finally:
        if backup is not None:
            if state["restore_cache"] and (backup / "previous").is_dir():
                try:
                    if os.path.lexists(cache):
                        cache.rename(backup / "failed")
                    (backup / "previous").rename(cache)
                except OSError as exc:
                    log_warn(f"Codex ({home.name}) /acg 快取還原失敗:{exc}")
                    return
            shutil.rmtree(backup, ignore_errors=True)


def _ensure_codex_home(
    codex: str,
    home: Path,
    install_verb: str,
    repository: str,
    ref: "str | None",
    *,
    shared_plugins_synced: bool = False,
) -> bool:
    label = home.name
    env = {**os.environ, "CODEX_HOME": str(home)}
    config = _codex_config(home)
    if config is None:
        log_warn(f"Codex ({label}) 設定檔無法讀取,略過 /acg")
        return False

    marketplaces = config.get("marketplaces")
    market = marketplaces.get(MARKETPLACE) if isinstance(marketplaces, dict) else None
    plugins = config.get("plugins")
    plugin_entry = plugins.get(PLUGIN) if isinstance(plugins, dict) else None
    enabled = isinstance(plugin_entry, dict) and plugin_entry.get("enabled", True) is not False
    cached = _codex_cached_version(home)
    target_version = _target_version(ref)
    needs_market_move = isinstance(market, dict) and bool(ref) and market.get("ref") != ref

    if isinstance(market, dict) and not needs_market_move and enabled and target_version and cached == target_version:
        log_info(f"Codex ({label}) plugin 已是最新 ({cached})")
        return True

    if isinstance(market, dict) and not needs_market_move and enabled and ref is None and shared_plugins_synced:
        log_info(f"Codex ({label}) 共用 plugins 已同步")
        return True

    previous_args = _marketplace_restore_args(market) if needs_market_move and isinstance(market, dict) else None
    cache_dir = home / "plugins" / "cache" / MARKETPLACE / MARKETPLACE
    removed_old = False
    added_new = False

    with _backup_codex_cache(home) as backup_state:
        try:
            if needs_market_move:
                removed = _run_codex(codex, env, "marketplace", "remove", MARKETPLACE)
                if removed.returncode != 0:
                    log_warn(
                        f"Codex ({label}) /acg 沒有改到 {ref}:"
                        f"{_error_summary(removed) or 'marketplace remove 失敗'}"
                    )
                    return False
                removed_old = True
                market = None

            if not isinstance(market, dict):
                add_args = (
                    ("marketplace", "add", repository, "--ref", ref)
                    if ref
                    else ("marketplace", "add", repository)
                )
                added = _run_codex(codex, env, *add_args)
                if added.returncode != 0 and ref and not getattr(sys, "frozen", False):
                    added = _run_codex(codex, env, "marketplace", "add", repository)
                if added.returncode != 0:
                    log_warn(
                        f"Codex ({label}) 沒有裝上 /acg:"
                        f"{_error_summary(added) or 'marketplace add 失敗'}"
                    )
                    if removed_old:
                        _restore_codex_marketplace(
                            codex, env, label, remove_current=False, previous_args=previous_args,
                        )
                        backup_state["restore_cache"] = not cache_dir.exists()
                    return False
                added_new = True
            elif ref is None and enabled and not shared_plugins_synced:
                _run_codex(codex, env, "marketplace", "upgrade", MARKETPLACE)

            done = _run_codex(codex, env, install_verb, PLUGIN)
            if done.returncode != 0:
                log_warn(
                    f"Codex ({label}) 沒有裝上 /acg:"
                    f"{_error_summary(done) or f'exit {done.returncode}'}"
                )
                if added_new or removed_old:
                    _restore_codex_marketplace(
                        codex, env, label, remove_current=added_new,
                        previous_args=previous_args if removed_old else None,
                    )
                backup_state["restore_cache"] = True
                return False
        except BaseException:
            if added_new or removed_old:
                try:
                    _restore_codex_marketplace(
                        codex, env, label, remove_current=added_new,
                        previous_args=previous_args if removed_old else None,
                    )
                except (OSError, subprocess.SubprocessError) as restore_exc:
                    log_warn(f"Codex ({label}) /acg 還原失敗:{restore_exc}")
            raise
    log_success(f"已在 Codex ({label}) 裝上 acg plugin")
    return True


def _ensure_codex(repository: str) -> None:
    codex = codex_binary()
    if codex is None:
        return
    homes = codex_plugin_homes()
    if not homes:
        return
    try:
        probe_env = {**os.environ, "CODEX_HOME": str(homes[0])}
        commands = _codex_plugin_commands(codex, probe_env)
    except (OSError, subprocess.SubprocessError) as exc:
        log_warn(f"Codex /acg 沒有更新:{exc}")
        return

    install_verb = (
        "add" if "add" in commands
        else ("install" if "install" in commands else None)
    )
    if install_verb is None or "marketplace" not in commands:
        log_warn("這台的 Codex 版本不支援 plugin 安裝,略過 Codex 的 /acg")
        return

    ref = _release_ref()
    synced_plugins: set[str] = set()
    for home in homes:
        pkey = _resolved_key(home / "plugins")
        try:
            ok = _ensure_codex_home(
                codex, home, install_verb, repository, ref,
                shared_plugins_synced=(pkey in synced_plugins),
            )
            if ok:
                synced_plugins.add(pkey)
        except (OSError, subprocess.SubprocessError) as exc:
            log_warn(f"Codex ({home.name}) /acg 沒有更新:{exc}")


# --- Antigravity ----------------------------------------------------------


def _agy_plugin_root() -> Path:
    return HOME / ".gemini" / "config" / "plugins" / MARKETPLACE


def _agy_installed_version() -> "str | None":
    root = _agy_plugin_root()
    if not root.is_dir():
        return None
    return _plugin_version_in(root)


def _is_valid_plugin_dir(
    path: Path, expected_version: "str | None", *, allowed_root: "Path | None" = None,
) -> bool:
    if allowed_root is not None and not _path_stays_within(path, allowed_root):
        return False
    if not path.is_dir() or not (path / ".claude-plugin" / "plugin.json").is_file():
        return False
    if allowed_root is not None and not _tree_stays_within(path, allowed_root):
        return False
    if expected_version is None:
        return True
    return _plugin_version_in(path) == expected_version


def _local_plugin_source(expected_version: "str | None") -> "Path | None":
    """Find a local copy of this exact version's plugin/ directory."""
    if expected_version:
        claude_cache = (
            HOME / ".claude" / "plugins" / "cache" / MARKETPLACE / MARKETPLACE / expected_version
        )
        if _is_valid_plugin_dir(claude_cache, expected_version, allowed_root=HOME):
            return claude_cache
        for home in codex_plugin_homes():
            codex_cache = (
                home / "plugins" / "cache" / MARKETPLACE / MARKETPLACE / expected_version
            )
            allowed = HOME if _is_home_codex_dir(home) else home
            if _is_valid_plugin_dir(codex_cache, expected_version, allowed_root=allowed):
                return codex_cache

    bundle_dir = getattr(sys, "_MEIPASS", "")
    if bundle_dir:
        bundle_root = Path(bundle_dir)
        bundled = bundle_root / "plugin"
        if _is_valid_plugin_dir(bundled, expected_version, allowed_root=bundle_root):
            return bundled

    if not getattr(sys, "frozen", False):
        checkout_root = Path(__file__).resolve().parents[1]
        checkout = checkout_root / "plugin"
        if _is_valid_plugin_dir(checkout, expected_version, allowed_root=checkout_root):
            return checkout

    return None


class _BoundedDecompressStream(io.BufferedIOBase):
    """Cap total decompressed bytes across the entire tar stream, including skipped members."""

    def __init__(self, stream: gzip.GzipFile, limit: int) -> None:
        self._stream = stream
        self._limit = limit
        self.total = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> bytes:
        remaining = self._limit - self.total + 1
        if remaining <= 0:
            raise ValueError(f"decompressed plugin archive exceeds {self._limit} bytes")
        to_read = remaining if size is None or size < 0 else min(size, remaining)
        data = self._stream.read(to_read)
        self.total += len(data)
        if self.total > self._limit:
            raise ValueError(f"decompressed plugin archive exceeds {self._limit} bytes")
        return data


def _extract_plugin_from_tarball(archive: Path, dest: Path) -> Path:
    """Safely extract only regular files under <top>/plugin/ into dest/plugin."""
    if archive.stat().st_size > _MAX_TARBALL_BYTES:
        raise ValueError(f"plugin archive exceeds {_MAX_TARBALL_BYTES} bytes")
    plugin_root = (dest / "plugin").resolve()
    plugin_root.mkdir(parents=True, exist_ok=True)
    inspected = 0
    extracted_files = 0
    extracted_bytes = 0
    try:
        with gzip.open(archive, "rb") as gz:
            bounded = _BoundedDecompressStream(gz, _MAX_DECOMPRESSED_BYTES)
            with tarfile.open(fileobj=bounded, mode="r|") as tar:
                for member in tar:
                    inspected += 1
                    if inspected > _MAX_ARCHIVE_MEMBERS:
                        raise ValueError(f"plugin archive exceeds {_MAX_ARCHIVE_MEMBERS} entries")
                    if not member.isfile():
                        continue
                    parts = Path(member.name).parts
                    if len(parts) < 3 or parts[1] != "plugin":
                        continue
                    rel = Path(*parts[2:])
                    if rel.is_absolute() or ".." in rel.parts:
                        raise ValueError(f"unsafe archive path: {member.name}")
                    target = (plugin_root / rel).resolve()
                    if plugin_root not in target.parents:
                        raise ValueError(f"archive member escapes destination: {member.name}")
                    extracted_files += 1
                    if extracted_files > _MAX_EXTRACTED_FILES:
                        raise ValueError(f"plugin archive exceeds {_MAX_EXTRACTED_FILES} files")
                    if member.size < 0 or extracted_bytes + member.size > _MAX_EXTRACTED_BYTES:
                        raise ValueError(f"extracted plugin exceeds {_MAX_EXTRACTED_BYTES} bytes")
                    stream = tar.extractfile(member)
                    if stream is None:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with stream, target.open("wb") as out:
                        while True:
                            chunk = stream.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            extracted_bytes += len(chunk)
                            if extracted_bytes > _MAX_EXTRACTED_BYTES:
                                raise ValueError(f"extracted plugin exceeds {_MAX_EXTRACTED_BYTES} bytes")
                            out.write(chunk)
    except EOFError as exc:
        raise tarfile.ReadError("truncated plugin archive") from exc
    if not (plugin_root / ".claude-plugin" / "plugin.json").is_file():
        raise RuntimeError("release archive does not contain plugin/.claude-plugin/plugin.json")
    return plugin_root


class _HttpsOnlyRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme.lower() != "https":
            raise ValueError(f"refusing non-HTTPS redirect: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoHttpHandler(HTTPHandler):
    def http_open(self, req):
        raise ValueError(f"refusing non-HTTPS request: {req.full_url}")


_HTTPS_OPENER = build_opener(_HttpsOnlyRedirectHandler, _NoHttpHandler)


def urlopen(request: Request, *, timeout: int = _DOWNLOAD_TIMEOUT):
    return _HTTPS_OPENER.open(request, timeout=timeout)


def _validate_repository(repository: str) -> str:
    parts = repository.split("/") if isinstance(repository, str) else []
    if (
        len(parts) != 2
        or not all(_REPO_SEGMENT.fullmatch(part) for part in parts)
        or any(part in (".", "..") or part.startswith("-") for part in parts)
    ):
        raise ValueError(f"invalid plugin repository: {repository!r}")
    return repository


def _fetch_tarball(url: str, destination: Path) -> None:
    if not url.startswith("https://github.com/"):
        raise ValueError(f"unexpected plugin archive URL: {url}")
    request = Request(url, headers={"User-Agent": "ai-config-plugin-installer"})  # noqa: S310 上行已驗證 https://github.com/
    try:
        total = 0
        with urlopen(request, timeout=_DOWNLOAD_TIMEOUT) as response, destination.open("wb") as out:
            final_url = response.geturl() if hasattr(response, "geturl") else None
            if isinstance(final_url, str) and urlsplit(final_url).scheme.lower() != "https":
                raise ValueError(f"refusing non-HTTPS redirect: {final_url}")
            headers = getattr(response, "headers", None)
            length_header = headers.get("Content-Length") if headers is not None else None
            if length_header is not None:
                try:
                    declared = int(length_header)
                except ValueError:
                    declared = None
                if declared is not None and declared > _MAX_TARBALL_BYTES:
                    raise ValueError(f"plugin archive exceeds {_MAX_TARBALL_BYTES} bytes")
            while True:
                chunk = response.read(_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_TARBALL_BYTES:
                    raise ValueError(f"plugin archive exceeds {_MAX_TARBALL_BYTES} bytes")
                out.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def _download_plugin_source(repository: str, ref: "str | None", dest: Path) -> Path:
    repository = _validate_repository(repository)
    if ref is not None and (not _REF_SEGMENT.fullmatch(ref) or ".." in ref):
        raise ValueError(f"invalid plugin release ref: {ref!r}")
    archive = dest / "source.tar.gz"
    urls = (
        [f"https://github.com/{repository}/archive/refs/tags/{ref}.tar.gz"]
        if ref
        else [f"https://github.com/{repository}/archive/HEAD.tar.gz"]
    )
    if ref and not getattr(sys, "frozen", False):
        urls.append(f"https://github.com/{repository}/archive/HEAD.tar.gz")

    last_error: Exception | None = None
    for index, url in enumerate(urls):
        try:
            _fetch_tarball(url, archive)
            return _extract_plugin_from_tarball(archive, dest)
        except HTTPError as exc:
            last_error = exc
            if exc.code != 404 or index == len(urls) - 1:
                raise
    assert last_error is not None
    raise last_error


@contextmanager
def _agy_plugin_dir(repository: str, ref: "str | None") -> Iterator[Path]:
    expected = _target_version(ref)
    local = _local_plugin_source(expected)
    if local is not None:
        yield local
        return
    with tempfile.TemporaryDirectory(prefix="acg-plugin-") as tmp:
        yield _download_plugin_source(repository, ref, Path(tmp))


def _install_agy_plugin(agy: str, source: Path, home: "Path | None" = None) -> "subprocess.CompletedProcess[str]":
    env = None if home is None else {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    return subprocess.run(
        [agy, "plugin", "install", str(source)],
        capture_output=True, text=True, **UTF8, timeout=_SUBPROCESS_TIMEOUT,
        check=False, stdin=subprocess.DEVNULL, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _update_agy_plugin_in_place(agy: str, source: Path) -> str:
    """Bring the installed plugin up to date file by file; '' when done, else why not.

    agy swaps the whole folder, which Windows refuses while any Antigravity
    holds it, so an editor left open kept the plugin versions behind
    (2026-12-24: 1.0.182 under acg 1.0.196). agy writes the new copy into an
    empty home instead, and only the files move over. The version file goes
    last: an update that stopped halfway still counts as the old version.
    """
    root = _agy_plugin_root()
    version_file = Path(".claude-plugin", "plugin.json")
    if not _is_valid_plugin_dir(root, None, allowed_root=HOME):
        return "還沒裝過,不能就地更新"
    with tempfile.TemporaryDirectory(prefix="acg-agy-plugin-", ignore_cleanup_errors=True) as tmp:
        home = Path(tmp)
        done = _install_agy_plugin(agy, source, home)
        fresh = home / ".gemini" / "config" / "plugins" / MARKETPLACE
        if done.returncode != 0 or not _is_valid_plugin_dir(fresh, _plugin_version_in(source), allowed_root=home):
            return _error_summary(done) or "agy 沒有產生新的外掛"
        wanted = {path.relative_to(fresh) for path in fresh.rglob("*") if path.is_file()}
        for relative in sorted(wanted, key=lambda path: (path == version_file, path)):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            handle, staged = tempfile.mkstemp(prefix=".acg-", dir=target.parent)
            os.close(handle)
            try:
                shutil.copyfile(fresh / relative, staged)
                shutil.copymode(fresh / relative, staged)
                os.replace(staged, target)
            except BaseException:
                os.unlink(staged)
                raise
    for path in sorted(root.rglob("*"), reverse=True):
        relative = path.relative_to(root)
        # .in_use 是 agy 記錄哪些行程在用這個外掛的地方
        if relative.parts[0] == ".in_use" or relative in wanted:
            continue
        with contextlib.suppress(OSError):    # 刪不掉的舊檔不影響新版;資料夾只有空的刪得掉
            path.rmdir() if path.is_dir() else path.unlink()
    return ""


def _ensure_agy(repository: str) -> None:
    agy = agy_binary()
    if agy is None:
        return
    ref = _release_ref()
    expected = _target_version(ref)
    installed = _agy_installed_version()
    if expected and installed == expected:
        log_info(f"Antigravity plugin 已是最新 ({installed})")
        return
    try:
        with _agy_plugin_dir(repository, ref) as source_dir:
            done = _install_agy_plugin(agy, source_dir)
            if done.returncode != 0:
                reason = _error_summary(done) or f"exit {done.returncode}"
                if installed is None or (left := _update_agy_plugin_in_place(agy, source_dir)):
                    log_warn(f"Antigravity 沒有裝上 /acg:{reason}" + (f";{left}" if installed else ""))
                    return
            log_success("已在 Antigravity 裝上 acg plugin")
    except (
        OSError, ValueError, RuntimeError, subprocess.SubprocessError,
        tarfile.TarError, HTTPException,
    ) as exc:
        log_warn(f"Antigravity /acg 沒有更新:{exc}")


# --- Entry point ----------------------------------------------------------


def installed_plugin_versions() -> dict[str, "str | dict[str, str | None] | None"]:
    """Read-only snapshot of installed acg plugin versions per tool."""
    return {
        "claude": _claude_installed_version(),
        "codex": {str(home): _codex_installed_version(home) for home in codex_plugin_homes()},
        "agy": _agy_installed_version(),
    }


def changed_plugin_tools(before: dict, after: dict) -> set[str]:
    """Return tools whose installed acg plugin version changed to a non-empty version."""
    changed: set[str] = set()
    for name in ("claude", "agy"):
        after_ver = after.get(name)
        if isinstance(after_ver, str) and after_ver and after_ver != before.get(name):
            changed.add(name)
    before_codex = before.get("codex")
    after_codex = after.get("codex")
    if isinstance(after_codex, dict):
        prev_map = before_codex if isinstance(before_codex, dict) else {}
        for home, after_ver in after_codex.items():
            if isinstance(after_ver, str) and after_ver and after_ver != prev_map.get(home):
                changed.add("codex")
                break
    return changed


def ensure(repository: str) -> set[str]:
    if os.environ.get(OPT_OUT):
        log_info(f"{OPT_OUT} 已設定,略過 /acg plugin")
        return set()
    before = installed_plugin_versions()
    _ensure_claude(repository)
    _ensure_codex(repository)
    _ensure_agy(repository)
    after = installed_plugin_versions()
    return changed_plugin_tools(before, after)


# --- Local read-only status -----------------------------------------------


def _claude_installed_version() -> "str | None":
    registry = HOME / ".claude" / "plugins" / "installed_plugins.json"
    if registry.is_file():
        try:
            data = json.loads(registry.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and isinstance(data.get("plugins"), dict):
            entries = data["plugins"].get(PLUGIN)
            if isinstance(entries, list):
                user_entry = next(
                    (
                        item for item in entries
                        if isinstance(item, dict) and item.get("scope") == "user"
                    ),
                    next(
                        (
                            item for item in entries
                            if isinstance(item, dict) and "scope" not in item
                        ),
                        None,
                    ),
                )
                if user_entry is not None:
                    version = user_entry.get("version")
                    if isinstance(version, str) and version.strip():
                        return version.strip()
                    install_path = user_entry.get("installPath")
                    if isinstance(install_path, str) and install_path:
                        return _plugin_version_in(Path(install_path))
            return None

    newest = _newest_version_dir(HOME / ".claude" / "plugins" / "cache" / MARKETPLACE / MARKETPLACE)
    if newest is None:
        return None
    return _plugin_version_in(newest) or newest.name


def _codex_installed_version(home: Path) -> "str | None":
    config = _codex_config(home)
    if config is None:
        return None
    plugins = config.get("plugins")
    entry = plugins.get(PLUGIN) if isinstance(plugins, dict) else None
    if not (isinstance(entry, dict) and entry.get("enabled", True) is not False):
        return None
    return _codex_cached_version(home)


def plugin_status() -> dict[str, dict[str, object]]:
    """Read-only per-tool acg plugin state from local files (no network, no CLI calls)."""
    codex_avail = codex_binary() is not None
    homes = {home.name: _codex_installed_version(home) for home in codex_plugin_homes()}
    codex_versions = set(homes.values())
    codex_version = next(iter(codex_versions)) if len(codex_versions) == 1 else None
    return {
        "claude": {
            "available": claude_binary() is not None,
            "version": _claude_installed_version(),
        },
        "codex": {
            "available": codex_avail,
            "version": codex_version,
            "homes": homes,
        },
        "agy": {
            "available": agy_binary() is not None,
            "version": _agy_installed_version(),
        },
    }


def _report_single_tool(label: str, version: "str | None", expected: "str | None") -> None:
    if version:
        if expected and version != expected:
            log_warn(f"{label}: {version} (CLI is {expected}; run {ENTRYPOINT} update)")
        else:
            log_success(f"{label}: {version}")
    else:
        log_warn(f"{label}: not installed (run {ENTRYPOINT} update)")


def report_plugin_status(tool: str = "all") -> None:
    """Print installed acg plugin versions for the requested tool(s)."""
    status = plugin_status()
    expected = _target_version(_release_ref())
    shown = 0

    for name in ("claude", "codex", "agy"):
        if tool not in ("all", name):
            continue
        info = status[name]
        available = bool(info["available"])
        if name == "codex":
            homes = info["homes"]
            assert isinstance(homes, dict)
            installed_any = any(ver is not None for ver in homes.values())
            if not available and not installed_any:
                continue
            shown += 1
            if len(homes) <= 1:
                ver = next(iter(homes.values()), None)
                _report_single_tool("codex", ver if isinstance(ver, str) else None, expected)
            else:
                values = list(homes.values())
                if all(isinstance(v, str) and v == values[0] for v in values):
                    ver = values[0]
                    assert isinstance(ver, str)
                    if expected and ver != expected:
                        log_warn(
                            f"codex: {ver} across {len(homes)} homes "
                            f"(CLI is {expected}; run {ENTRYPOINT} update)"
                        )
                    else:
                        log_success(f"codex: {ver} ({len(homes)} homes)")
                else:
                    detail = ", ".join(
                        f"{home}: {ver or 'not installed'}" for home, ver in homes.items()
                    )
                    log_warn(f"codex: {detail} (run {ENTRYPOINT} update)")
        else:
            version = info["version"]
            ver_str = version if isinstance(version, str) else None
            if not available and not ver_str:
                continue
            shown += 1
            _report_single_tool(name, ver_str, expected)

    if shown == 0:
        log_info("No supported AI CLIs detected")
