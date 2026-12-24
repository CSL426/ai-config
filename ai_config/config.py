"""Persistent user configuration for the standalone CLI."""

import json
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

CONFIG_ENV = "AI_CONFIG_CONFIG"
DATA_REPO_ENV = "AI_CONFIG_REPO"
REMOTE_PROVIDERS = frozenset({"git", "gdrive"})
GDRIVE_FOLDER_DEFAULT = "ai-config"
# visible: 檔案放在「我的雲端硬碟」看得到;hidden: appDataFolder 隱藏空間
GDRIVE_SPACES = frozenset({"visible", "hidden"})
GDRIVE_SPACE_DEFAULT = "visible"
# 共用記憶整理的設定。config.json 每台機器各一份、不同步,所以預設值寫在
# 用到它的模組裡,只有要改的機器才寫進來;鍵名跟 gdrive_space 一樣是扁平的
MEMORY_SETTINGS = frozenset({
    "memory_journal_keep_days",
    "memory_journal_keep_min",
    "memory_journal_prune_hint",
    "memory_handoff_done_grace_hours",
    "memory_handoff_stale_archive_days",
    "memory_handoff_archive_keep_days",
    "memory_handoff_force_percent",
    "memory_note_size_warn_kb",
})


class ConfigError(RuntimeError):
    """Raised when the persistent configuration cannot be read or written."""


def _home(environ: "Mapping[str, str] | None" = None) -> Path:
    environment = os.environ if environ is None else environ
    return Path(environment.get("HOME", str(Path.home()))).expanduser()


def config_path(environ: "dict[str, str] | None" = None) -> Path:
    environment = os.environ if environ is None else environ
    override = environment.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()

    home = _home(environment)
    windows_mode = (
        os.name == "nt" or environment.get("AI_CONFIG_PLATFORM") == "windows"
    )
    if windows_mode and environment.get("APPDATA"):
        return Path(environment["APPDATA"]) / "ai-config" / "config.json"
    if sys.platform == "darwin":
        return (
            home
            / "Library"
            / "Application Support"
            / "ai-config"
            / "config.json"
        )
    if environment.get("XDG_CONFIG_HOME"):
        return (
            Path(environment["XDG_CONFIG_HOME"]) / "ai-config" / "config.json"
        )
    return home / ".config" / "ai-config" / "config.json"


def default_data_repo(environ: "dict[str, str] | None" = None) -> Path:
    return _home(environ) / ".acg" / "data"


def legacy_default_data_repo(
    environ: "dict[str, str] | None" = None,
) -> Path:
    """1.0.31 以前的預設位置;未設定 config 的機器仍要找得到它。"""
    return _home(environ) / "ai-config" / "data"


def load_config(path: "Path | None" = None) -> dict[str, Any]:
    target = path or config_path()
    if not target.exists():
        return {}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError(
            f"Cannot read configuration file {target}: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise ConfigError(
            f"Configuration file must contain a JSON object: {target}"
        )
    data_repo = payload.get("data_repo")
    if data_repo is not None and not isinstance(data_repo, str):
        raise ConfigError(f"data_repo must be a string in {target}")
    remote_provider = payload.get("remote_provider")
    if remote_provider is not None and not isinstance(remote_provider, str):
        raise ConfigError(f"remote_provider must be a string in {target}")
    if remote_provider is not None and remote_provider not in REMOTE_PROVIDERS:
        raise ConfigError(
            f"remote_provider must be git or gdrive in {target}"
        )
    for key in ("gdrive_folder", "gdrive_folder_id", "gdrive_space"):
        if payload.get(key) is not None and not isinstance(payload[key], str):
            raise ConfigError(f"{key} must be a string in {target}")
    space = payload.get("gdrive_space")
    if space is not None and space not in GDRIVE_SPACES:
        raise ConfigError(f"gdrive_space must be visible or hidden in {target}")
    for key in sorted(MEMORY_SETTINGS):
        value = payload.get(key)
        # bool 是 int 的子類別:true 不能被讀成 1;小數、Infinity、NaN 也不收
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ConfigError(f"{key} must be a non-negative integer in {target}")
    return payload


def normalize_gdrive_space(value: "str | None") -> str:
    if value is None:
        return GDRIVE_SPACE_DEFAULT
    space = value.strip().lower()
    if space not in GDRIVE_SPACES:
        raise ConfigError("gdrive_space must be visible or hidden")
    return space


def configured_gdrive_space(
    environ: "dict[str, str] | None" = None,
) -> str:
    value = load_config(config_path(environ)).get("gdrive_space")
    return normalize_gdrive_space(value if isinstance(value, str) else None)


def normalize_gdrive_folder(value: "str | None") -> str:
    """Turn user input like `` Backups / ai-config `` into ``Backups/ai-config``.

    Segments are relative to My Drive; both slash styles are accepted because
    Windows users type backslashes by reflex.
    """
    if value is None:
        return GDRIVE_FOLDER_DEFAULT
    segments = []
    for raw_segment in value.replace("\\", "/").split("/"):
        segment = raw_segment.strip()
        if segment:
            segments.append(segment)
    if not segments:
        return GDRIVE_FOLDER_DEFAULT
    if any(segment in (".", "..") for segment in segments):
        raise ConfigError(f"Google Drive folder path is invalid: {value!r}")
    return "/".join(segments)


def configured_gdrive_folder(
    environ: "dict[str, str] | None" = None,
) -> str:
    value = load_config(config_path(environ)).get("gdrive_folder")
    return normalize_gdrive_folder(value if isinstance(value, str) else None)


def configured_gdrive_folder_id(
    environ: "dict[str, str] | None" = None,
) -> "str | None":
    value = load_config(config_path(environ)).get("gdrive_folder_id")
    return value if isinstance(value, str) and value else None


def memory_setting(key: str, default: int) -> int:
    """This machine's value for one of ``MEMORY_SETTINGS``, or ``default`` when unset.

    load_config() has already refused anything but a non-negative integer,
    so a typo stops the command with the file named instead of quietly
    running on the default: these decide what prune deletes.
    """
    if key not in MEMORY_SETTINGS:
        raise KeyError(key)
    value = load_config().get(key)
    return default if value is None else value


def configured_data_repo() -> "Path | None":
    override = os.environ.get(DATA_REPO_ENV)
    if override:
        return Path(override).expanduser().resolve()
    data_repo = load_config().get("data_repo")
    if not data_repo:
        return None
    return Path(data_repo).expanduser().resolve()


def configured_remote_provider() -> str:
    override = os.environ.get("AI_CONFIG_PROVIDER")
    if override:
        if override not in REMOTE_PROVIDERS:
            raise ConfigError("AI_CONFIG_PROVIDER must be git or gdrive")
        return override
    provider = load_config().get("remote_provider")
    return provider if isinstance(provider, str) and provider else "git"


def save_data_repo(
    data_repo: Path,
    path: "Path | None" = None,
    remote_provider: "str | None" = None,
    gdrive_folder: "str | None" = None,
    gdrive_folder_id: "str | None" = None,
    gdrive_space: "str | None" = None,
) -> Path:
    if remote_provider is not None and remote_provider not in REMOTE_PROVIDERS:
        raise ConfigError("remote_provider must be git or gdrive")
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    current: dict[str, Any] = {}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current = loaded
        except (OSError, UnicodeError, json.JSONDecodeError):
            pass

    current["data_repo"] = str(data_repo.resolve())
    if remote_provider == "gdrive":
        current["remote_provider"] = "gdrive"
    elif remote_provider == "git" and "remote_provider" in current:
        current["remote_provider"] = "git"
    if gdrive_space is not None:
        current["gdrive_space"] = normalize_gdrive_space(gdrive_space)
    if gdrive_folder is not None:
        current["gdrive_folder"] = normalize_gdrive_folder(gdrive_folder)
        # 資料夾 id 綁定 Drive 上的實體;使用者事後在 Drive 裡搬動資料夾也不會失聯
        if gdrive_folder_id:
            current["gdrive_folder_id"] = gdrive_folder_id
        else:
            current.pop("gdrive_folder_id", None)

    return _write(target, current)


def save_value(key: str, value: object, path: "Path | None" = None) -> Path:
    """Set one key of this machine's configuration, or drop it with None."""
    # locking 要用到 paths,而 paths 要先讀這份設定
    from .locking import exclusive_lock

    target = path or config_path()
    with exclusive_lock(".acg-config.lock") as acquired:
        if not acquired:
            raise ConfigError("另一個 acg 正在改這台的設定,請再試一次")
        # 讀不懂的檔不能蓋掉:裡面還有資料庫的位置
        current = load_config(target)
        if value is None:
            current.pop(key, None)
        else:
            current[key] = value
        target.parent.mkdir(parents=True, exist_ok=True)
        return _write(target, current)


def _write(target: Path, current: "dict[str, Any]") -> Path:
    payload = json.dumps(
        current,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary.write(payload)
            temporary.write("\n")
            temporary_path = Path(temporary.name)
        if os.name != "nt":
            temporary_path.chmod(0o600)
        os.replace(temporary_path, target)
    except OSError as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise ConfigError(
            f"Cannot write configuration file {target}: {exc}"
        ) from exc
    return target
