"""The journal capture on the other two hosts: Codex and Antigravity.

Claude Code installs the remember plugin through its own marketplace and
acg only points its journal at the shared notebook. Codex and Antigravity
read the same rule block and are told to read the same journal, but nothing
ever installed the capture there, so their sessions never reached it: the
project journal recorded one tool's work and called it the project's.

Codex installs a pinned Remember snapshot through a local marketplace and
users approve its hooks in Codex. Antigravity has no per-plugin manifest, so
acg manages one entry in its shared ~/.gemini/config/hooks.json.
"""

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import tomllib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import memory_journal, memory_paths, remember_snapshot
from .locking import exclusive_lock
from .paths import CODEX_HOME, HOME
from .review import strip_extended_prefix
from .safety import is_reparse_point

_ROLLBACK_PREFIX = ".remember-rollback-"
_ROLLBACK_COMMITTED = "committed"

CODEX_MARKETPLACE_REPO = remember_snapshot.REPOSITORY
CODEX_MARKETPLACE = remember_snapshot.MARKETPLACE
CODEX_PLUGIN = remember_snapshot.PLUGIN
CODEX_PLUGIN_REF = f"{CODEX_PLUGIN}@{CODEX_MARKETPLACE}"
CODEX_REVIEW_HINT = "有 Codex hook 要核准：用該設定目錄開啟 Codex，在 /hooks 檢查並核准"
AGY_HOOKS = HOME / ".gemini" / "config" / "hooks.json"
AGY_KEY = "remember"
# remember 的 Antigravity 轉接腳本;它自己的安裝器就是綁這三個事件
_AGY_EVENT_SCRIPTS = {
    "SessionStart": "agy-session-start-hook.sh",
    "PreInvocation": "agy-pre-invocation-hook.sh",
    "Stop": "agy-stop-hook.sh",
}
_AGY_TIMEOUT = 30


@dataclass
class HostState:
    installed: bool
    version: str = ""
    # None 表示這個 host 沒有信任這回事(Antigravity)
    trusted: "bool | None" = None
    detail: str = ""


def _version_key(name: str) -> tuple:
    return tuple(
        (0, int(piece)) if piece.isdigit() else (1, piece)
        for piece in name.split(".")
    )


def _newest_version_dir(root: Path) -> "Path | None":
    if not root.is_dir():
        return None
    candidates = [p for p in root.iterdir() if p.is_dir()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: _version_key(p.name))


def claude_plugin_root() -> "Path | None":
    """Claude Code's installed remember, the scripts Antigravity is pointed at."""
    return _newest_version_dir(memory_journal.REMEMBER_PLUGIN_CACHE)


# --- Codex ---------------------------------------------------------------


def codex_homes() -> list[Path]:
    """Every Codex home on this machine, the default one first.

    A shell function can point CODEX_HOME at a different directory per
    account (~/.codex-work, ~/.codex-personal), and each keeps its own
    plugins and its own hook trust. Reporting only ~/.codex then describes
    a home the user may never actually run in.
    """
    found = [CODEX_HOME] if (CODEX_HOME / "config.toml").is_file() else []
    found.extend(
        path
        for path in sorted(HOME.glob(".codex-*"))
        if path.is_dir() and (path / "config.toml").is_file()
    )
    return found or [CODEX_HOME]


def _remember_homes() -> tuple[Path, list[Path]]:
    explicit = os.environ.get("CODEX_HOME", "").strip()
    if explicit:
        chosen = Path(os.path.abspath(Path(explicit).expanduser()))
        if chosen.parent != HOME or not (
            chosen.name == ".codex" or chosen.name.startswith(".codex-")
        ):
            return chosen, [chosen]
        homes = [chosen, *(home for home in codex_homes() if home != chosen)]
        return CODEX_HOME, homes
    return CODEX_HOME, codex_homes()


def codex_config(home: "Path | None" = None) -> dict:
    path = (home or CODEX_HOME) / "config.toml"
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"讀不了 Codex 設定 {path}:{exc}") from exc


def _cache_root(plugins: Path) -> Path:
    return plugins / "cache" / CODEX_MARKETPLACE / CODEX_PLUGIN


def codex_plugin_dir(home: "Path | None" = None) -> "Path | None":
    return _newest_version_dir(_cache_root((home or CODEX_HOME) / "plugins"))


def _plugin_enabled(config: dict) -> bool:
    plugins = config.get("plugins", {})
    entry = plugins.get(CODEX_PLUGIN_REF) if isinstance(plugins, dict) else None
    return isinstance(entry, dict) and entry.get("enabled", True) is True


def codex_review_lines(homes: Iterable[Path]) -> list[str]:
    """What still needs `/hooks`, per account; nothing when Codex says every hook is approved.

    An account Codex cannot be asked about keeps the general reminder.
    """
    from .codex_hook_trust import unapproved

    lines = []
    for home in dict.fromkeys(homes):
        waiting = unapproved(home)
        if waiting is None:
            lines.append(f"{CODEX_REVIEW_HINT}（{home.name}：問不到目前的核准狀態）")
        elif waiting:
            lines.append(f"{CODEX_REVIEW_HINT}（{home.name} 還沒核准：{'、'.join(waiting)}）")
    return lines


def codex_trusted(config: dict) -> bool:
    """Whether a Remember approval is recorded. Codex validates its hash."""
    hooks = config.get("hooks")
    state = hooks.get("state", {}) if isinstance(hooks, dict) else {}
    if not isinstance(state, dict):
        return False
    # 實際的 key 長這樣:remember@remember-dev:hooks/hooks.codex.json:session_end:0:0
    return any(
        key.startswith(f"{CODEX_PLUGIN_REF}:") and "hooks.codex.json" in key
        and isinstance(record, dict) and bool(record.get("trusted_hash"))
        for key, record in state.items()
    )


def codex_state(home: "Path | None" = None) -> HostState:
    try:
        config = codex_config(home)
    except RuntimeError as exc:
        return HostState(installed=False, detail=str(exc))
    plugin_dir = codex_plugin_dir(home)
    if not _plugin_enabled(config):
        return HostState(installed=False)
    if plugin_dir is None:
        return HostState(installed=False, detail="設定裡有但快取不見了,重新安裝")
    return HostState(
        installed=True,
        version=plugin_dir.name,
        trusted=codex_trusted(config),
    )


def _run_codex(*args: str, home: "Path | None" = None) -> subprocess.CompletedProcess:
    binary = shutil.which("codex")
    if binary is None:
        raise RuntimeError("找不到 codex 指令,Codex 這邊先跳過")
    env = {**os.environ, "CODEX_HOME": str(home)} if home is not None else None
    result = subprocess.run(
        [binary, "plugin", *args],
        env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=False, timeout=300,
    )
    if result.returncode != 0:
        lines = [line.strip() for line in (result.stderr or result.stdout).splitlines() if line.strip()]
        # clap 把原因印在 Usage 前面;只取最後幾行會剩下用法說明,看不出哪裡錯
        reason = [line for line in lines if line.lower().startswith("error")] or lines[-3:]
        raise RuntimeError(
            f"codex plugin {' '.join(args)} 失敗:" + " / ".join(reason)
        )
    return result


def _codex_plugin_commands() -> frozenset:
    """The verbs this Codex's `plugin` takes; empty when it has no plugins at all.

    Codex grew plugins around 0.15x (0.77 has none) and renamed install to
    add along the way, so a machine one version behind refused `add`.
    """
    binary = shutil.which("codex")
    if binary is None:
        raise RuntimeError("找不到 codex 指令,Codex 這邊先跳過")
    probe = subprocess.run(
        [binary, "plugin", "--help"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=60,
    )
    if probe.returncode != 0:
        return frozenset()
    return _help_commands(probe.stdout)


def _help_commands(text: str) -> frozenset:
    commands, inside = set(), False
    for line in text.splitlines():
        if line.strip() == "Commands:":
            inside = True
            continue
        if inside:
            if not line.startswith(" ") or not line.strip():
                break
            commands.add(line.split()[0])
    return frozenset(commands)


def _verb(commands: frozenset, *choices: str) -> str:
    found = next((verb for verb in choices if verb in commands), None)
    if found is None:
        raise RuntimeError(f"這台 Codex 的 plugin 沒有 {' 或 '.join(choices)} 子指令:{', '.join(sorted(commands))}")
    return found


def _codex_from_npm() -> bool:
    from .autoupdate import _is_npm_install

    binary = shutil.which("codex")
    return bool(binary) and _is_npm_install(binary)


def codex_version() -> str:
    binary = shutil.which("codex")
    if binary is None:
        return ""
    result = subprocess.run(
        [binary, "--version"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=60,
    )
    return result.stdout.strip() or result.stderr.strip()


def _install_verb() -> str:
    commands = _codex_plugin_commands()
    # 0.125 的 plugin 只有 marketplace:先檢查,免得加了 marketplace 才發現裝不了
    if "marketplace" not in commands or not commands & {"add", "install"}:
        raise RuntimeError(
            f"這台的 Codex({codex_version() or '版本不明'})還不能安裝 plugin,"
            "要先升級 Codex 才裝得了 remember"
            + ("(這台是 npm 安裝的,建議改用官方獨立安裝版)" if _codex_from_npm() else "")
        )
    return _verb(commands, "add", "install")


def _marketplace(config: dict) -> dict | None:
    markets = config.get("marketplaces", {})
    market = markets.get(CODEX_MARKETPLACE) if isinstance(markets, dict) else None
    if market is not None and not isinstance(market, dict):
        raise RuntimeError(f"Codex 的 {CODEX_MARKETPLACE} marketplace 格式不符")
    return market


def _marketplace_args(market: dict | None, store: Path) -> list[str]:
    if market is None:
        return []
    source = market.get("source")
    source_type = market.get("source_type")
    if isinstance(source, str):
        if source_type == "local" and remember_snapshot.managed_source(store, Path(source)):
            return [source]
        if source_type == "git" and source in {
            CODEX_MARKETPLACE_REPO,
            f"https://github.com/{CODEX_MARKETPLACE_REPO}",
            f"https://github.com/{CODEX_MARKETPLACE_REPO}.git",
        }:
            args = [source]
            if ref := market.get("ref"):
                args.extend(["--ref", ref])
            for path in market.get("sparse_paths", []):
                args.extend(["--sparse", path])
            return args
    raise RuntimeError(f"Codex 的 {CODEX_MARKETPLACE} marketplace 使用其他來源，請先確認該設定")


def _norm_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(strip_extended_prefix(str(path))))


def _codex_cache_groups(
    homes: list[Path], configs: dict[Path, dict],
) -> dict[Path, list[Path]]:
    allowed_plugins = {
        _norm_path(home.resolve() / "plugins")
        for home in homes
        if not is_reparse_point(home)
    }
    groups: dict[Path, list[Path]] = {}
    for home in configs:
        plugins = home / "plugins"
        resolved = Path(strip_extended_prefix(str(plugins.resolve())))
        if _norm_path(resolved) not in allowed_plugins:
            raise RuntimeError(f"Codex 的 plugins 連結未指向已知設定目錄：{plugins}")
        cache = _cache_root(resolved)
        memory_paths.assert_plain_path(cache, directory=True)
        groups.setdefault(cache, []).append(home)
    return groups


def _config_home(home: Path, known_homes: list[Path]) -> Path:
    path = home / "config.toml"
    memory_paths.assert_plain_path(home, directory=True)
    if path.is_symlink():
        raw_target = Path(strip_extended_prefix(str(path.readlink())))
        target = Path(os.path.abspath(home / raw_target))
        allowed_homes = {_norm_path(candidate): candidate for candidate in known_homes}
        owner = allowed_homes.get(_norm_path(target.parent))
        if (
            os.path.normcase(target.name) != os.path.normcase(path.name)
            or owner is None
            or not target.is_file()
        ):
            raise RuntimeError(f"Codex 的設定連結未指向已知設定檔：{path}")
        path = owner / path.name
    memory_paths.assert_plain_path(path, directory=False)
    return path.parent


def _recover_cache_rollbacks(cache: Path) -> bool:
    """Recover or clean up leftover `.remember-rollback-*` dirs after an interrupted swap."""
    parent = cache.parent
    if not parent.is_dir() or is_reparse_point(parent):
        return False
    memory_paths.assert_plain_path(parent, directory=True)
    rollbacks = [
        entry for entry in parent.iterdir()
        if entry.name.startswith(_ROLLBACK_PREFIX)
    ]
    if not rollbacks:
        return False
    pending: list[tuple[float, Path]] = []
    obsolete: list[Path] = []
    for backup in rollbacks:
        if is_reparse_point(backup) or not backup.is_dir():
            raise RuntimeError(f"不安全的 Remember 回滾目錄：{backup}")
        committed = backup / _ROLLBACK_COMMITTED
        previous = backup / "previous"
        if os.path.lexists(committed) or not os.path.lexists(previous):
            obsolete.append(backup)
            continue
        memory_paths._assert_tree(previous)
        if not previous.is_dir():
            raise RuntimeError(f"不安全的 Remember 回滾快取：{previous}")
        pending.append((backup.stat().st_mtime, backup))
    recovered = False
    if pending:
        pending.sort(key=lambda item: item[0], reverse=True)
        _, chosen = pending[0]
        if os.path.lexists(cache):
            if is_reparse_point(cache):
                raise RuntimeError(f"不安全的 Remember 快取路徑：{cache}")
            cache.rename(chosen / "failed")
        (chosen / "previous").rename(cache)
        obsolete.append(chosen)
        obsolete.extend(backup for _, backup in pending[1:])
        recovered = True
    for backup in obsolete:
        shutil.rmtree(backup)
    return recovered


def _rollback_cache_dir(cache: Path, backup: Path, previous: Path) -> None:
    if os.path.lexists(cache):
        cache.rename(backup / "failed")
    if previous.exists():
        previous.rename(cache)


@contextmanager
def _preserve_cache(cache: Path) -> Iterator[None]:
    # Codex replaces the version directory even when the manifest's version is
    # unchanged, and discards other versions. Keep the previous cache for rollback.
    cache.parent.mkdir(parents=True, exist_ok=True)
    _recover_cache_rollbacks(cache)
    backup = Path(tempfile.mkdtemp(prefix=_ROLLBACK_PREFIX, dir=cache.parent))
    previous = backup / "previous"
    try:
        if cache.exists():
            cache.rename(previous)
    except OSError:
        backup.rmdir()
        raise
    try:
        yield
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        try:
            _rollback_cache_dir(cache, backup, previous)
        except OSError as rollback:
            raise RuntimeError(f"{exc}；快取還原失敗，原始快取保留在 {backup}：{rollback}") from exc
        shutil.rmtree(backup)
        raise
    except BaseException:
        try:
            _rollback_cache_dir(cache, backup, previous)
        except OSError:
            raise
        shutil.rmtree(backup)
        raise
    else:
        (backup / _ROLLBACK_COMMITTED).write_text("ok\n", encoding="utf-8")
        shutil.rmtree(backup)


def _restore_marketplaces(
    changed: list[Path], known: dict[Path, list[str]], snapshot: Path,
) -> list[str]:
    errors = []
    for home in reversed(changed):
        try:
            current = _marketplace(codex_config(home))
            if current is not None:
                if current.get("source_type") != "local" or current.get("source") != str(snapshot):
                    continue
                _run_codex("marketplace", "remove", CODEX_MARKETPLACE, home=home)
            if known[home]:
                _run_codex("marketplace", "add", *known[home], home=home)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            errors.append(f"{home.name}: {exc}")
    return errors


def _install_group(
    cache: Path, homes: list[Path], config_homes: dict[Path, Path],
    known: dict[Path, list[str]], snapshot: remember_snapshot.Snapshot, verb: str,
) -> list[Path]:
    _recover_cache_rollbacks(cache)
    missing_owners = list(dict.fromkeys(
        config_homes[home] for home in homes
        if not _plugin_enabled(codex_config(config_homes[home]))
    ))
    installed = cache / snapshot.version
    # Codex can load a newer cached version even if the marketplace has an older pin.
    clean = remember_snapshot.installed_matches(installed, snapshot) and [
        path for path in cache.iterdir() if path.is_dir()
    ] == [installed]
    changed = []
    try:
        for home in homes:
            owner = config_homes[home]
            market = _marketplace(codex_config(owner))
            if market and market.get("source_type") == "local" and market.get("source") == str(snapshot.path):
                continue
            changed.append(owner)
            if market:
                _run_codex("marketplace", "remove", CODEX_MARKETPLACE, home=owner)
            _run_codex("marketplace", "add", str(snapshot.path), home=owner)
        if not clean or missing_owners:
            targets = missing_owners or [
                next((home for home in homes if config_homes[home] == home), homes[0])
            ]
            with _preserve_cache(cache):
                for owner in targets:
                    _run_codex(verb, CODEX_PLUGIN_REF, home=owner)
                    if (
                        not remember_snapshot.installed_matches(installed, snapshot)
                        or not _plugin_enabled(codex_config(owner))
                    ):
                        raise RuntimeError(f"Codex ({owner.name}) 未完成 Remember 快照安裝")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        errors = _restore_marketplaces(changed, known, snapshot.path)
        if errors:
            raise RuntimeError(f"{exc}；marketplace 還原失敗：{' / '.join(errors)}") from exc
        raise
    except BaseException:
        _restore_marketplaces(changed, known, snapshot.path)
        raise
    return (
        homes if not clean or missing_owners
        else [home for home in homes if config_homes[home] in changed]
    )


def install_codex(*, installed_only: bool = False) -> list[str]:
    """Install a clean snapshot, or refresh already-enabled profiles only."""
    try:
        return _install_codex(installed_only=installed_only)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Codex Remember 安裝失敗：{exc}") from exc


def _install_codex(*, installed_only: bool) -> list[str]:
    primary, homes = _remember_homes()
    if not installed_only:
        verb = _install_verb()
    with exclusive_lock(".ai-config-remember-codex.lock") as acquired:
        if not acquired:
            raise RuntimeError("另一個 acg 正在更新 Codex Remember")
        configs = {}
        config_homes = {}
        known_homes = list(dict.fromkeys([primary, *homes]))
        for home in homes:
            config = codex_config(home)
            if not installed_only or _plugin_enabled(config):
                owner = _config_home(home, known_homes)
                memory_paths.assert_plain_path(owner / ".tmp" / "marketplaces" / CODEX_MARKETPLACE, directory=True)
                config_homes[home] = owner
                configs[home] = config
        if not configs:
            return []
        if installed_only:
            verb = _install_verb()
        store = primary / ".acg" / "remember"
        known = {
            config_homes[home]: _marketplace_args(_marketplace(config), store)
            for home, config in configs.items()
        }
        groups = _codex_cache_groups(known_homes, configs)
        snapshot = remember_snapshot.prepare(store)
        changed = []
        for cache, members in groups.items():
            changed.extend(_install_group(cache, members, config_homes, known, snapshot, verb))
        if changed:
            labels = ", ".join(home.name for home in changed)
            return [
                f"Codex Remember 已安裝 {snapshot.version} 快照（{labels}）", *codex_review_lines(changed),
            ]
        return [] if installed_only else codex_review_lines(configs)


def remove_codex() -> list[str]:
    lines = []
    if codex_state().installed or codex_plugin_dir() is not None:
        _run_codex(_verb(_codex_plugin_commands(), "remove", "uninstall"), CODEX_PLUGIN_REF)
        lines.append("Codex 移除 remember")
    marketplaces = codex_config().get("marketplaces", {})
    if isinstance(marketplaces, dict) and CODEX_MARKETPLACE in marketplaces:
        _run_codex("marketplace", "remove", CODEX_MARKETPLACE)
        lines.append(f"Codex 移除 marketplace {CODEX_MARKETPLACE}")
    return lines


# --- Antigravity ----------------------------------------------------------


def agy_entry(plugin_root: Path) -> dict:
    """The one key remember owns in the shared hooks file, same shape it writes."""
    entry: dict = {"enabled": True}
    for event, script in _AGY_EVENT_SCRIPTS.items():
        # 正斜線在每個平台的 bash 都認得;整段 quote 才擋得住路徑裡的引號
        path = str(plugin_root / "scripts" / script).replace("\\", "/")
        entry[event] = [{
            "type": "command",
            "command": f"bash {shlex.quote(path)}",
            "timeout": _AGY_TIMEOUT,
        }]
    return entry


def _load_agy_hooks() -> dict:
    if not AGY_HOOKS.is_file():
        return {}
    try:
        data = json.loads(AGY_HOOKS.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"讀不了 Antigravity 的 hooks 檔 {AGY_HOOKS}:{exc}") from exc
    if not isinstance(data, dict):
        # 別的外掛的項目可能在裡面,壞了就不能拿空的蓋掉
        raise RuntimeError(f"Antigravity 的 hooks 檔不是物件,先手動處理:{AGY_HOOKS}")  # noqa: TRY004
    return data


def _write_agy_hooks(data: dict) -> None:
    memory_paths.assert_plain_path(AGY_HOOKS, directory=False)
    AGY_HOOKS.parent.mkdir(parents=True, exist_ok=True)
    memory_paths._write_text_atomic(
        AGY_HOOKS, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )


def _agy_script_paths(entry: dict) -> list[Path] | None:
    scripts: list[Path] = []
    for event in _AGY_EVENT_SCRIPTS:
        hooks = entry.get(event)
        if not isinstance(hooks, list) or not hooks:
            return None
        for hook in hooks:
            if not isinstance(hook, dict):
                return None
            command = hook.get("command")
            if not isinstance(command, str) or not command.strip():
                return None
            try:
                words = shlex.split(command)
            except ValueError:
                return None
            if len(words) < 2 or not words[1]:
                return None
            scripts.append(Path(words[1]))
    return scripts


def agy_state() -> HostState:
    try:
        data = _load_agy_hooks()
    except RuntimeError as exc:
        return HostState(installed=False, detail=str(exc))
    entry = data.get(AGY_KEY)
    if not isinstance(entry, dict):
        return HostState(installed=False)
    if entry.get("enabled") is False:
        return HostState(installed=False)
    scripts = _agy_script_paths(entry)
    if scripts is None:
        return HostState(
            installed=False,
            detail="Antigravity 的 remember hooks 項目格式不符(重跑 enable 會修復)",
        )
    if any(not path.is_file() for path in scripts):
        return HostState(
            installed=True,
            detail="指向的腳本不存在(remember 換版了?重跑 enable 會更新路徑)",
        )
    return HostState(installed=True, version=scripts[0].parent.parent.name)


def install_agy() -> list[str]:
    root = claude_plugin_root()
    if root is None:
        raise RuntimeError("Claude Code 這邊沒有 remember plugin,Antigravity 沒有腳本可以綁")
    for script in _AGY_EVENT_SCRIPTS.values():
        if not (root / "scripts" / script).is_file():
            raise RuntimeError(f"這版 remember 沒有 Antigravity 的轉接腳本:{script}")
    data = _load_agy_hooks()
    wanted = agy_entry(root)
    if data.get(AGY_KEY) == wanted:
        return []
    data[AGY_KEY] = wanted
    _write_agy_hooks(data)
    return [f"Antigravity 的 hooks 加入 remember(腳本來自 {root.name})"]


def refresh_agy() -> list[str]:
    """Follow the Remember plugin to its current version once the one these hooks name is gone.

    Claude Code updates the plugin by itself and deletes the old version;
    Antigravity then stopped writing the journal without a word.
    """
    entry = _load_agy_hooks().get(AGY_KEY)
    if not isinstance(entry, dict) or entry.get("enabled") is False:
        return []
    scripts = _agy_script_paths(entry)
    if scripts is None or all(path.is_file() for path in scripts):
        return []
    return install_agy()


def remove_agy() -> list[str]:
    data = _load_agy_hooks()
    if AGY_KEY not in data:
        return []
    del data[AGY_KEY]
    _write_agy_hooks(data)
    return ["Antigravity 的 hooks 移除 remember"]


HOSTS = ("codex", "agy")
_BINARIES = {"codex": "codex", "agy": "agy"}


def available(host: str) -> bool:
    """Whether that CLI exists here at all; a host that is absent is not a gap."""
    return shutil.which(_BINARIES[host]) is not None


def state(host: str) -> HostState:
    """One line per host; for Codex that means every home this machine has."""
    if host != "codex":
        return agy_state()
    _, homes = _remember_homes()
    if len(homes) == 1:
        return codex_state(homes[0])
    states = [(home, codex_state(home)) for home in homes]
    missing = [home.name for home, found in states if not found.installed]
    untrusted = [
        home.name for home, found in states
        if found.installed and found.trusted is False
    ]
    first = states[0][1]
    if missing:
        return HostState(
            installed=False,
            detail=f"這台有 {len(homes)} 個 Codex home,尚未安裝:{', '.join(missing)}",
        )
    if untrusted:
        return HostState(
            installed=True, version=first.version, trusted=False,
            detail=f"尚未信任:{', '.join(untrusted)}",
        )
    return HostState(
        installed=True, version=first.version, trusted=True,
        detail=f"{len(homes)} 個 home 都已就緒",
    )


def install(host: str) -> list[str]:
    return install_codex() if host == "codex" else install_agy()


def remove(host: str) -> list[str]:
    return remove_codex() if host == "codex" else remove_agy()
