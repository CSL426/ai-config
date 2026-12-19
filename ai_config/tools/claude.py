"""Claude Code: staging projection, init, apply.
Claude is the source of truth — init syncs everything, including deletions."""

import json
import shutil
from pathlib import Path

from .. import data_marketplaces, handoff_reminder, shared_hooks
from ..categories import selected_paths
from ..claude_plugin import preserve_release_ref, without_release_ref
from ..claude_synced import recorded_left_out, shadowed_repo_skills
from ..console import log_error, log_header, log_info, log_success, log_warn
from ..fsops import copy_file_to_stage, mirror_dir, overlay_dir_to_stage, safe_cp
from ..hooks import preserve_hooks, without_hooks
from ..instructionblocks import gather_memory_block
from ..localsettings import (
    filter_settings,
    merge_settings,
    read_settings,
    shared_settings,
    write_settings,
)
from ..mirrors import refresh_shared_both_copies
from ..paths import (
    CLAUDE_HOME,
    CLAUDE_MANAGED_DIRS,
    CLAUDE_MANAGED_FILES,
    CLAUDE_VENDOR_SKILL_DIRS,
    SCRIPT_DIR,
    claude_source_dir,
)
from ..safety import assert_managed_paths_safe

# Values that are per-machine by nature: permission allowlists grow locally,
# and env carries paths like CODEX_HOME that name a specific home directory.
# Claude Code sets env vars without a shell, so "~" is not expanded and a
# portable form does not exist. model and modelSettings are switched freely
# in the UI, so syncing them would undo the user's current choice on every
# apply; they are left to each machine and kept out of the repository.
# autoMode holds the environment description auto mode learns on this
# machine: internal hosts, private repository names, where secrets live.
# statusLine is synced: the script it names travels with the repository and
# the command is written with "~", which the status line runs through a shell.
# advisorModel 跟 model 一樣是這台機器的選擇,每台各設各的;
# switchModelsOnFlag 也是在介面上選的,只存在於這台時 apply 會把它洗掉
_MACHINE_LOCAL_SETTINGS = frozenset({
    "permissions", "env", "model", "modelSettings", "effortLevel", "autoMode", "advisorModel",
    "switchModelsOnFlag",
})
_SETTINGS_LABEL = "Claude settings.json"


def filter_claude_settings(text: str) -> str:
    filtered = filter_settings(text, _MACHINE_LOCAL_SETTINGS, _SETTINGS_LABEL)
    document = json.loads(filtered)
    cleaned = data_marketplaces.portable(without_release_ref(
        handoff_reminder.without_settings(without_hooks(document))
    ))
    return (
        filtered if cleaned == document
        else json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n"
    )


def merge_claude_settings(source_text: str, target_text: str) -> str:
    merged = merge_settings(
        source_text, target_text, _MACHINE_LOCAL_SETTINGS, _SETTINGS_LABEL
    )
    document = json.loads(merged)
    target = json.loads(target_text.lstrip("\ufeff"))
    preserved = data_marketplaces.local(shared_hooks.project_claude(preserve_release_ref(
        handoff_reminder.preserve_settings(preserve_hooks(document, target), target),
        target,
    )))
    return (
        merged if preserved == document
        else json.dumps(preserved, ensure_ascii=False, indent=2) + "\n"
    )


def shared_claude_settings(text: str) -> dict[str, object]:
    return data_marketplaces.portable(without_release_ref(handoff_reminder.without_settings(
        without_hooks(shared_settings(text, _MACHINE_LOCAL_SETTINGS, _SETTINGS_LABEL))
    )))


def _stage_filtered_settings(source: Path, destination: Path) -> None:
    write_settings(
        source, destination, filter_claude_settings(read_settings(source))
    )


def stage_projection(dst: Path, *, category: str = "all") -> None:
    src = claude_source_dir()
    dst.mkdir(parents=True, exist_ok=True)
    for name in selected_paths(CLAUDE_MANAGED_FILES, category):
        if name == "settings.json" and (src / name).is_file():
            _stage_filtered_settings(src / name, dst / name)
        else:
            copy_file_to_stage(src / name, dst / name)
    for name in selected_paths(CLAUDE_MANAGED_DIRS, category):
        overlay_dir_to_stage(
            src / name, dst / name, exclude_dir_names=CLAUDE_VENDOR_SKILL_DIRS,
            exclude_top_names=_synced_from_account(src, name),
        )


def _synced_from_account(src: Path, name: str) -> frozenset[str]:
    """Repository skills Claude Code already gets from the claude.ai account.

    They stay in the repository (Codex and agy still install them) but leave
    Claude's projection, so apply removes the local copy that would load
    next to the synced one, and puts it back once the account drops it.
    """
    if name != "skills":
        return frozenset()
    return frozenset(shadowed_repo_skills(src / name))


def preflight_init() -> bool:
    src = CLAUDE_HOME
    dst = SCRIPT_DIR / "claude"

    if not src.is_dir():
        log_error(f"Claude config directory not found: {src}")
        return False

    assert_managed_paths_safe(
        src, tuple(CLAUDE_MANAGED_FILES), tuple(CLAUDE_MANAGED_DIRS)
    )
    assert_managed_paths_safe(
        dst, tuple(CLAUDE_MANAGED_FILES), tuple(CLAUDE_MANAGED_DIRS)
    )
    return True


def init() -> bool:
    log_header("Init Claude")
    if not preflight_init():
        return False
    src = CLAUDE_HOME
    dst = SCRIPT_DIR / "claude"

    for name in CLAUDE_MANAGED_FILES:
        if (src / name).is_file():
            if name == "settings.json":
                _stage_filtered_settings(src / name, dst / name)
                log_success(
                    "settings.json (filtered, machine-local settings excluded)"
                )
            else:
                stored = (dst / name).read_bytes() if (dst / name).is_file() else b""
                safe_cp(src / name, dst / name)
                if name == "CLAUDE.md":
                    # 規則區塊的文字以資料庫為準;還沒更新的機器不能把舊版推回去
                    gathered = (dst / name).read_bytes()
                    kept = gather_memory_block(gathered, stored)
                    if kept != gathered:
                        (dst / name).write_bytes(kept)
                log_success(name)
        elif (dst / name).is_file():
            (dst / name).unlink()
            log_info(f"{name} removed (no longer in {src})")

    for name in CLAUDE_MANAGED_DIRS:
        # apply 沒把這些裝到 Claude,live 少了它們不代表要從 repo 刪掉
        kept = (
            _synced_from_account(dst, name) | recorded_left_out()
            if name == "skills" else frozenset()
        )
        if (src / name).is_dir():
            mirror_dir(
                src / name, dst / name,
                exclude_dir_names=CLAUDE_VENDOR_SKILL_DIRS,
                exclude_top_names=kept,
            )
            log_success(f"{name}/")
            _warn_local_edits_not_gathered(src / name, dst / name, kept)
        elif (dst / name).is_dir():
            _remove_except(dst / name, kept)
            log_info(f"{name}/ removed (no longer in {src})")

    for name in refresh_shared_both_copies():
        log_success(f"shared/both/{name} (follows skills/{name})")

    log_success("Claude init complete")
    return True


def _same_tree(left: Path, right: Path) -> bool:
    def files(root: Path) -> dict[str, bytes]:
        return {
            path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*") if path.is_file()
        }
    try:
        return right.is_dir() and files(left) == files(right)
    except OSError:
        return False


def _warn_local_edits_not_gathered(live: Path, repo: Path, kept: frozenset[str]) -> None:
    # 本機那份不收也不顯示的話,使用者改了它會以為存進資料庫了,下次 apply 才被移走
    edited = sorted(
        name for name in kept
        if (live / name).is_dir() and not _same_tree(live / name, repo / name)
    )
    if edited:
        log_warn(
            "這些技能 Claude 用 claude.ai 同步的那份,本機資料夾的改動沒收進資料庫,"
            f"下次 apply 會移走(會先備份): {', '.join(edited)}"
        )


def _remove_except(directory: Path, kept: frozenset[str]) -> None:
    if not kept:
        shutil.rmtree(directory)
        return
    for child in directory.iterdir():
        if child.name in kept:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def apply_internal(src: Path, dst: Path, *, category: str = "all") -> None:
    for name in selected_paths(CLAUDE_MANAGED_FILES, category):
        if not (src / name).is_file():
            continue
        if name == "settings.json":
            source = src / name
            destination = dst / name
            if destination.is_file():
                merged = merge_claude_settings(
                    read_settings(source),
                    read_settings(destination),
                )
                write_settings(source, destination, merged)
                log_success(
                    "settings.json (merged, preserved machine-local settings)"
                )
            else:
                filtered = filter_claude_settings(read_settings(source))
                document = json.loads(filtered)
                fresh = data_marketplaces.local(shared_hooks.project_claude(document))
                write_settings(
                    source,
                    destination,
                    filtered if fresh == document
                    else json.dumps(fresh, ensure_ascii=False, indent=2) + "\n",
                )
                log_success(
                    "settings.json (fresh copy, machine-local settings excluded)"
                )
        else:
            safe_cp(src / name, dst / name)
            log_success(name)

    for name in selected_paths(CLAUDE_MANAGED_DIRS, category):
        if (src / name).is_dir():
            mirror_dir(
                src / name, dst / name,
                exclude_dir_names=CLAUDE_VENDOR_SKILL_DIRS,
            )
            log_success(f"{name}/")
        if name == "skills":
            left_out = skills_left_out(src)
            if left_out:
                log_info(
                    f"claude.ai 已同步 {len(left_out)} 個技能,Claude 用帳號那份,"
                    f"本機不另裝(Codex/agy 照裝): {', '.join(left_out)}"
                )


def skills_left_out(stage: Path) -> list[str]:
    """Repository skills this staged projection leaves out for claude.ai sync."""
    repo_skills = claude_source_dir() / "skills"
    if not repo_skills.is_dir() or not (stage / "skills").is_dir():
        return []
    return sorted(
        entry.name for entry in repo_skills.iterdir()
        if entry.is_dir()
        and entry.name not in CLAUDE_VENDOR_SKILL_DIRS
        and not entry.name.startswith(".")
        and not (stage / "skills" / entry.name).exists()
    )
