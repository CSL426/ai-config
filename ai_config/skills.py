"""Skill syncing: copy each skill whole (SKILL.md rewritten for the tool), shared
skill projection, and managed-orphan reconciliation."""

import os
import shutil
from pathlib import Path

from .console import log_info, log_warn
from .frontmatter import sanitize_skill_frontmatter
from .fsops import is_excluded, mirror_dir
from .paths import ACKNOWLEDGED_NAME, MANIFEST_NAME, SCRIPT_DIR, tilde


def _safe_skill_name(name: str) -> bool:
    return (
        bool(name)
        and Path(name).name == name
        and name not in (".", "..")
        and "\\" not in name
        and not Path(name).is_absolute()
    )


def _write_skill_document(source: Path, destination: Path, default_name: str) -> None:
    source_stat = source.stat()
    content = source.read_text(encoding="utf-8")
    destination.write_text(
        sanitize_skill_frontmatter(content, default_name),
        encoding="utf-8",
        newline="\n",
    )
    os.utime(
        destination,
        ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns),
    )


def sync_skills(src_skills: Path, dst_skills: Path) -> None:
    if not src_skills.is_dir():
        return
    dst_skills.mkdir(parents=True, exist_ok=True)
    for skill_dir in sorted(src_skills.iterdir()):
        if not skill_dir.is_dir() or skill_dir.name.startswith("."):
            continue
        if not _safe_skill_name(skill_dir.name):
            raise RuntimeError(f"Unsafe staged skill name: {skill_dir.name}")
        dst_skill = dst_skills / skill_dir.name
        if dst_skill.exists():
            shutil.rmtree(dst_skill)
        dst_skill.mkdir(parents=True, exist_ok=True)

        skill_md = skill_dir / "SKILL.md"
        if skill_md.is_file():
            _write_skill_document(
                skill_md,
                dst_skill / "SKILL.md",
                skill_dir.name,
            )
        # 整個技能都要帶過去:只挑 examples/references/scripts/agents 時,
        # templates/、data/、assets/ 與根目錄的檔案在 Codex 和 agy 都不見,
        # 手動補回去也會被下一次 apply 刪掉
        for entry in sorted(skill_dir.iterdir()):
            if entry.name == "SKILL.md" or is_excluded(entry):
                continue
            if entry.is_symlink():
                raise RuntimeError(f"Refusing symlink in skill: {entry}")
            if entry.is_dir():
                mirror_dir(entry, dst_skill / entry.name)
            elif entry.is_file():
                shutil.copy2(entry, dst_skill / entry.name)


# `acg share` 只搬這些項目;收集時更新共用副本也照同一份清單
SHARED_ITEMS = ("SKILL.md", "examples", "references", "scripts", "agents")


def copy_shared_items(source: Path, dest: Path) -> int:
    copied = 0
    for item in SHARED_ITEMS:
        src = source / item
        if src.is_file():
            shutil.copy2(src, dest / item)
            copied += 1
        elif src.is_dir():
            shutil.copytree(src, dest / item)
            copied += sum(1 for f in (dest / item).rglob("*") if f.is_file())
    return copied


def refresh_shared_both_copies() -> "list[str]":
    """Re-copy claude/shared/both/<name> from claude/skills/<name>.

    Projection applies shared/both after claude/skills, so a snapshot taken by
    `share` would shadow every later edit of the Claude skill in Codex and
    Antigravity. A both copy of a Claude skill is never a variant (variants go
    to shared/codex or shared/agy, which this leaves alone), so it follows the
    skill. Returns the names whose copy changed.
    """
    shared_both = SCRIPT_DIR / "claude" / "shared" / "both"
    skills = SCRIPT_DIR / "claude" / "skills"
    if not shared_both.is_dir() or not skills.is_dir():
        return []
    changed = []
    for copy in sorted(shared_both.iterdir()):
        source = skills / copy.name
        if not (copy / "SKILL.md").is_file() or not (source / "SKILL.md").is_file():
            continue
        if copy.is_symlink() or source.is_symlink():
            raise RuntimeError(f"Refusing symlink in shared skill: {copy}")
        before = _tree_bytes(copy)
        shutil.rmtree(copy)
        copy.mkdir()
        copy_shared_items(source, copy)
        if _tree_bytes(copy) != before:
            changed.append(copy.name)
    return changed


def _tree_bytes(root: Path) -> "dict[str, bytes]":
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def sync_shared_skills(tool: str, dst_skills: Path) -> None:
    """Project shared skills (claude/shared/{both,<tool>}) into a tool's skills
    dir. Source is ALWAYS the repo, never live ~/.claude/."""
    shared_root = SCRIPT_DIR / "claude" / "shared"
    if (shared_root / "both").is_dir():
        sync_skills(shared_root / "both", dst_skills)
    if (shared_root / tool).is_dir():
        sync_skills(shared_root / tool, dst_skills)


def project_agents_to_skills(agents_dir: Path, dst_skills: Path) -> None:
    if not agents_dir.is_dir():
        return
    dst_skills.mkdir(parents=True, exist_ok=True)
    for agent_file in sorted(agents_dir.glob("*.md")):
        if not agent_file.is_file():
            continue
        dst_skill = dst_skills / agent_file.stem
        dst_skill.mkdir(parents=True, exist_ok=True)
        _write_skill_document(
            agent_file,
            dst_skill / "SKILL.md",
            agent_file.stem,
        )


def _current_skill_names(staged_skills: Path) -> list[str]:
    if not staged_skills.is_dir():
        return []
    return sorted(p.name for p in staged_skills.iterdir() if p.is_dir())


def legacy_managed_skills(legacy: Path) -> list[str]:
    """Skills acg once wrote to a tool's old skills folder that are still there."""
    from .safety import is_reparse_point

    if not legacy.is_dir() or is_reparse_point(legacy):
        return []
    manifest = legacy / MANIFEST_NAME
    # 連到別處的 manifest 不是這個目錄的紀錄,不能拿來授權刪除
    if is_reparse_point(manifest) or not manifest.is_file():
        return []
    # 點開頭的是工具自己的(Codex 的 .system),舊版 acg 曾經碰過它
    return sorted(
        name
        for name in manifest.read_text(encoding="utf-8").splitlines()
        if _safe_skill_name(name)
        and not name.startswith(".")
        and (legacy / name).is_dir()
        and not is_reparse_point(legacy / name)
    )


def _holds_credential_files(skill: Path) -> bool:
    from .paths import EXCLUDED_FILES

    return any(path.name in EXCLUDED_FILES for path in skill.rglob("*"))


def retire_legacy_skills(legacy: Path, label: str) -> list[str]:
    """Remove the skills acg wrote to a tool's old folder once they are migrated.

    Migration copies them to the new folder, but the tool keeps reading both:
    on a Windows machine (2026-10-21) Codex loaded eleven skills twice, the old
    copies still carrying July's descriptions. Only names in the old manifest
    go, since that is acg's own record of what it wrote; a hand-installed
    skill and Codex's .system stay. apply has backed the folder up by now.

    The manifest stopped changing when the folder moved, so a name missing
    from the new folder was pruned there as an orphan or deleted by the user;
    the old copy goes too. A copy holding a credential-named file stays,
    because the backup leaves such files out.
    """
    from .safety import is_reparse_point

    # 連到別處的舊目錄就是那個目錄,動它的 manifest 等於動新位置的
    if not legacy.is_dir() or is_reparse_point(legacy):
        return []
    listed = legacy_managed_skills(legacy)
    kept = [name for name in listed if _holds_credential_files(legacy / name)]
    names = [name for name in listed if name not in kept]
    for name in names:
        shutil.rmtree(legacy / name)
    manifest = legacy / MANIFEST_NAME
    if manifest.is_file() and not is_reparse_point(manifest):
        # 還留著的(連結、含憑證檔的)繼續記著,status 才認得出是 acg 寫的
        remaining = [
            name
            for name in manifest.read_text(encoding="utf-8").splitlines()
            if _safe_skill_name(name) and os.path.lexists(legacy / name)
        ]
        if remaining:
            manifest.write_text(
                "".join(f"{name}\n" for name in remaining), encoding="utf-8", newline="\n"
            )
        else:
            manifest.unlink()
    if names:
        log_warn(
            f"Removed {len(names)} old {label} skill copies from {tilde(legacy)} "
            "(migrated earlier; the apply backup has them):"
        )
        for name in names:
            print(f"  {name}")
    if kept:
        log_warn(
            f"Left old {label} skill copies in {tilde(legacy)}: they hold "
            "credential-named files the backup would leave out; move those, then delete the copies"
        )
        for name in kept:
            print(f"  {name}")
    return names


def unmanaged_skills(dst_skills: Path) -> list[str]:
    """Skill directories present on disk that we never deployed.

    These are left alone by design (hand-installed skills must survive an
    apply), but they are invisible otherwise: a stale copy of a skill that
    also ships as a plugin shadows it silently. Surfacing them in `status`
    makes that drift visible without changing what apply prunes.
    """
    if not dst_skills.is_dir():
        return []
    manifest = dst_skills / MANIFEST_NAME
    if not manifest.is_file():
        return []
    managed = {
        name
        for name in manifest.read_text(encoding="utf-8").splitlines()
        if name
    }
    known = acknowledged_skills(dst_skills)
    return sorted(
        entry.name
        for entry in dst_skills.iterdir()
        if entry.is_dir()
        and not entry.name.startswith(".")
        and entry.name not in managed
        and entry.name not in known
    )


def _record_baseline(dst_skills: Path, incoming: "list[str]") -> None:
    """Mark everything already here, minus what we are about to deploy."""
    existing = {
        entry.name
        for entry in dst_skills.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    }
    baseline = existing - set(incoming)
    if not baseline:
        return
    marker = dst_skills / ACKNOWLEDGED_NAME
    merged = sorted(acknowledged_skills(dst_skills) | baseline)
    marker.write_text("\n".join(merged) + "\n", encoding="utf-8", newline="\n")


def acknowledged_skills(dst_skills: Path) -> set[str]:
    """Names the user has said are the tool's own, not worth reporting."""
    marker = dst_skills / ACKNOWLEDGED_NAME
    if not marker.is_file():
        return set()
    try:
        text = marker.read_text(encoding="utf-8")
    except OSError:
        return set()
    return {line.strip() for line in text.splitlines() if line.strip()}


def acknowledge_unmanaged(dst_skills: Path) -> list[str]:
    """Record every currently unmanaged skill as known, and return them.

    Deliberately a snapshot rather than a maintained list: whatever a tool
    ships today stops being reported, and anything it adds later shows up
    once so the user can decide again. Nothing here needs updating when a
    tool changes its bundled set.
    """
    names = unmanaged_skills(dst_skills)
    if not names:
        return []
    marker = dst_skills / ACKNOWLEDGED_NAME
    merged = sorted(acknowledged_skills(dst_skills) | set(names))
    marker.write_text("\n".join(merged) + "\n", encoding="utf-8", newline="\n")
    return names


def vendor_skill_candidates(
    live_skills: Path, repo_skills: Path, known: "frozenset[str]",
) -> list[str]:
    """Live skill directories the repository has never heard of.

    Claude's skills/ is an exact mirror with no manifest, so
    ``unmanaged_skills`` — which reads one — cannot see anything here. That
    is how skills/synced/ went unnoticed until apply was about to delete
    208 files of Claude Code's own first-party cache.

    A directory that appears live, is absent from the repository, and is
    not already excluded is either a skill someone installed by hand or the
    next vendor cache. Both are worth a line in status before apply runs.
    """
    if not live_skills.is_dir():
        return []
    repo_names = (
        {p.name for p in repo_skills.iterdir() if p.is_dir()}
        if repo_skills.is_dir() else set()
    )
    return sorted(
        p.name
        for p in live_skills.iterdir()
        if p.is_dir() and p.name not in repo_names and p.name not in known
    )


def managed_skill_orphans(staged_skills: Path, dst_skills: Path) -> list[str]:
    if not dst_skills.is_dir():
        return []
    manifest = dst_skills / MANIFEST_NAME
    current = set(_current_skill_names(staged_skills))
    orphans = []
    if manifest.is_file():
        for name in manifest.read_text(encoding="utf-8").splitlines():
            if not name:
                continue
            if not _safe_skill_name(name):
                log_warn(f"Ignoring unsafe managed skill name: {name}")
                continue
            if name not in current and (dst_skills / name).is_dir():
                orphans.append(name)
    return orphans


def reconcile_managed_skills(staged_skills: Path, dst_skills: Path) -> None:
    """Prune skills we managed previously but that left the source, leaving
    hand-installed skills untouched. Manifest: <dst>/.ai-config-managed."""
    if not dst_skills.is_dir():
        return
    manifest = dst_skills / MANIFEST_NAME
    current = _current_skill_names(staged_skills)

    # 第一次接管這個目錄時,先把既有的技能記成「已知」。
    # 沒有任何欄位能分辨官方內建與使用者自寫,但「在 acg 之前就存在」
    # 是可靠的訊號:那些不是 acg 放的,使用者也早就知道它們在。
    # 這裡不能用 unmanaged_skills():它在 manifest 還不存在時回空清單。
    if not manifest.is_file():
        _record_baseline(dst_skills, current)

    for name in managed_skill_orphans(staged_skills, dst_skills):
        shutil.rmtree(dst_skills / name)
        log_info(f"pruned orphan skill: {name}")

    manifest.write_text("\n".join(current) + "\n", encoding="utf-8", newline="\n")


def _hand_added(staged: Path, live: Path) -> list[str]:
    """Files inside a live managed skill that the repository does not have."""
    if not live.is_dir() or live.is_symlink():
        return []
    added = []
    for item in sorted(live.rglob("*")):
        relative = item.relative_to(live)
        if item.is_dir() or is_excluded(item) or (staged / relative).exists():
            continue
        added.append(relative.as_posix())
    return added


def _warn_hand_added(dst_skills: Path, found: "dict[str, list[str]]") -> None:
    # 同事把缺的資料庫 rsync 進 ~/.agents/skills,下一次 apply 就默默不見
    log_warn(f"這些檔案是直接加進 {tilde(dst_skills)} 的,apply 依資料庫重建技能時會刪掉:")
    for name, paths in found.items():
        for path in paths[:5]:
            print(f"    {name}/{path}")
        if len(paths) > 5:
            print(f"    {name}/…(另外 {len(paths) - 5} 個)")
    log_info(
        "apply 前已備份到 ~/.ai-config-backup/。要保留就放進 "
        "~/.claude/skills/<技能>/ 再 push,之後每次 apply 都會帶過去"
    )


def apply_managed_skills(staged_skills: Path, dst_skills: Path) -> None:
    if not staged_skills.is_dir():
        return
    dst_skills.mkdir(parents=True, exist_ok=True)
    skills = []
    for skill_dir in sorted(staged_skills.iterdir()):
        if skill_dir.is_dir() and not skill_dir.name.startswith("."):
            if not _safe_skill_name(skill_dir.name):
                raise RuntimeError(f"Unsafe staged skill name: {skill_dir.name}")
            skills.append(skill_dir)
    found = {
        skill.name: added
        for skill in skills
        if (added := _hand_added(skill, dst_skills / skill.name))
    }
    if found:
        _warn_hand_added(dst_skills, found)
    for skill_dir in skills:
        mirror_dir(skill_dir, dst_skills / skill_dir.name)
