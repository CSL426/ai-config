"""Antigravity CLI (~/.gemini/antigravity-cli/) projection and sync."""

import json
import os
import shutil
from pathlib import Path

from .. import memory_paths
from ..categories import includes
from ..console import log_header, log_info, log_success, log_warn
from ..fsops import copy_file_to_stage, first_existing_file, mirror_dir
from ..links import ensure_agy_shared_links, prepare_agy_canonical_skills
from ..localsettings import (
    filter_settings,
    merge_settings,
    read_settings,
    shared_settings,
    write_settings,
)
from ..paths import (
    AGY_CANONICAL_SKILLS,
    AGY_HOME,
    CLAUDE_HOME,
    SCRIPT_DIR,
    WINDOWS_MODE,
    claude_source_dir,
)
from ..safety import assert_managed_paths_safe
from ..skills import (
    apply_managed_skills,
    project_agents_to_skills,
    reconcile_managed_skills,
    sync_shared_skills,
    sync_skills,
)

_MACHINE_LOCAL_SETTINGS = frozenset({"trustedWorkspaces", "permissions"})
_SETTINGS_LABEL = "Antigravity settings.json"

# Regenerable Claude plugin state: safe to skip when projecting plugins/ to
# agy, since it's marketplace/install cache and per-plugin git checkouts, not
# user configuration. ".git" pack files are also read-only, which breaks
# shutil.copy2 on re-mirror.
PLUGIN_REGENERABLE_DIRS = frozenset({"cache", ".git"})


def filter_agy_settings(text: str) -> str:
    return filter_settings(text, _MACHINE_LOCAL_SETTINGS, _SETTINGS_LABEL)


def merge_agy_settings(source_text: str, target_text: str) -> str:
    return merge_settings(
        source_text, target_text, _MACHINE_LOCAL_SETTINGS, _SETTINGS_LABEL
    )


def shared_agy_settings(text: str) -> dict[str, object]:
    return shared_settings(text, _MACHINE_LOCAL_SETTINGS, _SETTINGS_LABEL)


def _replace_json_path(value: object, source: str, destination: str) -> object:
    if isinstance(value, str):
        return value.replace(source, destination)
    if isinstance(value, list):
        return [_replace_json_path(item, source, destination) for item in value]
    if isinstance(value, dict):
        return {
            key: _replace_json_path(item, source, destination)
            for key, item in value.items()
        }
    return value


def stage_projection(dst: Path, *, category: str = "all") -> None:
    src = SCRIPT_DIR / "agy"
    claude_src = claude_source_dir()
    dst.mkdir(parents=True, exist_ok=True)

    if includes(category, "settings"):
        mcp_source = first_existing_file(src / "mcp_config.json", claude_src / "mcp.json")
        if mcp_source is not None:
            copy_file_to_stage(mcp_source, dst / "mcp_config.json")

        settings = src / "settings.json"
        if settings.is_file():
            write_settings(
                settings,
                dst / "settings.json",
                filter_agy_settings(read_settings(settings)),
            )

    if includes(category, "skills"):
        project_agents_to_skills(claude_src / "agents", dst / "skills")
        if (src / "skills").is_dir():
            sync_skills(src / "skills", dst / "skills")
        if (claude_src / "skills").is_dir():
            sync_skills(claude_src / "skills", dst / "skills")
        sync_shared_skills("agy", dst / "skills")

    if includes(category, "settings") and (claude_src / "plugins").is_dir():
        mirror_dir(
            claude_src / "plugins",
            dst / "plugins",
            allow_internal_symlinks=True,
            exclude_dir_names=PLUGIN_REGENERABLE_DIRS,
        )
        registry = dst / "plugins" / "installed_plugins.json"
        if registry.is_file():
            registry_stat = registry.stat()
            document = json.loads(registry.read_text(encoding="utf-8"))
            document = _replace_json_path(
                document,
                str(CLAUDE_HOME / "plugins"),
                str(AGY_HOME / "plugins"),
            )
            registry.write_text(
                json.dumps(document, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            os.utime(
                registry,
                ns=(registry_stat.st_atime_ns, registry_stat.st_mtime_ns),
            )


def preflight_init() -> bool:
    src = AGY_HOME
    dst = SCRIPT_DIR / "agy"

    if not src.is_dir():
        return True

    assert_managed_paths_safe(src, ("settings.json",), ())
    assert_managed_paths_safe(dst, ("settings.json",), ())
    return True


def init() -> bool:
    log_header("Init Antigravity CLI")
    src = AGY_HOME
    dst = SCRIPT_DIR / "agy"
    if not src.is_dir():
        log_warn(f"Antigravity CLI directory not found: {src}")
        return True
    if not preflight_init():
        return False

    if (src / "settings.json").is_file():
        settings = src / "settings.json"
        write_settings(
            settings,
            dst / "settings.json",
            filter_agy_settings(read_settings(settings)),
        )
        log_success("settings.json (filtered, machine-local settings excluded)")

    log_info("All other files are projected from claude/ during apply — nothing else to init")
    log_success("Antigravity CLI init complete")
    return True


def final_settings(source: Path, destination: Path) -> str:
    """What apply writes to settings.json; the consent review reads the same text."""
    if destination.is_file():
        return merge_agy_settings(read_settings(source), read_settings(destination))
    return filter_agy_settings(read_settings(source))


def apply_internal(src: Path, dst: Path, *, category: str = "all") -> None:
    if includes(category, "skills"):
        prepare_agy_canonical_skills()

    if includes(category, "settings"):
        if (src / memory_paths.AGY_RULES_NAME).is_file():
            retired = memory_paths.live_memory_enabled() and memory_paths.legacy_agy_change()
            if memory_paths.install_agy_rules():
                log_success(memory_paths.AGY_RULES_LABEL)
                if retired:
                    log_success("移除 ~/.gemini/config/rules/acg-memory.md 的舊記憶區塊")
            if warning := memory_paths.agy_size_warning():
                log_warn(warning)
        if (src / "mcp_config.json").is_file():
            shutil.copy2(src / "mcp_config.json", dst / "mcp_config.json")
            log_success("mcp_config.json")

        if (src / "settings.json").is_file():
            source = src / "settings.json"
            destination = dst / "settings.json"
            exists = destination.is_file()
            write_settings(source, destination, final_settings(source, destination))
            log_success(
                "settings.json (merged, preserved machine-local settings)" if exists
                else "settings.json (fresh copy, machine-local settings excluded)"
            )

    if includes(category, "skills"):
        skill_destination = AGY_CANONICAL_SKILLS if WINDOWS_MODE else dst / "skills"
        if not WINDOWS_MODE:
            ensure_agy_shared_links()
        if (src / "skills").is_dir():
            if WINDOWS_MODE:
                skill_destination.mkdir(parents=True, exist_ok=True)
            apply_managed_skills(src / "skills", skill_destination)
            log_success("skills/")
        reconcile_managed_skills(src / "skills", skill_destination)
        if WINDOWS_MODE and skill_destination.is_dir():
            ensure_agy_shared_links()

    if includes(category, "settings") and (src / "plugins").is_dir():
        mirror_dir(
            src / "plugins",
            dst / "plugins",
            allow_internal_symlinks=True,
            exclude_dir_names=PLUGIN_REGENERABLE_DIRS,
        )
        log_success("plugins/")
