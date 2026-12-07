"""Shared-skill mirror drift detection (metadata.mirror-of / mirror-hash)."""

import hashlib
import re
import shutil
import tempfile
from pathlib import Path

from .console import CYAN, NC, log_info, log_success, log_warn
from .fsops import mirror_dir
from .paths import EXCLUDED_FILES, HOME, SCRIPT_DIR, tilde
from .safety import is_reparse_point


def _yaml_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    return value


def _frontmatter_value(skill_md: Path, key: str) -> str:
    lines = skill_md.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---":
        return ""
    in_metadata = False
    pattern = re.compile(rf"^[ \t]+{re.escape(key)}:[ \t]*(.*)$")
    for line in lines[1:]:
        if line == "---":
            break
        if re.match(r"^metadata:\s*$", line):
            in_metadata = True
            continue
        if in_metadata and line and not line[0].isspace():
            in_metadata = False
        if in_metadata and (match := pattern.match(line)):
            return _yaml_scalar(match.group(1))
    return ""


def _content_hash(path: Path) -> str:
    # INVARIANT: hash the LF form. A Windows checkout stores the same content
    # with CRLF endings, and hashing raw bytes reported that as mirror drift.
    data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(data).hexdigest()


def _skill_tree(root: Path) -> "dict[str, str]":
    """What projection would carry from a skill folder, hashed in LF form."""
    return {
        path.relative_to(root).as_posix(): _content_hash(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and not any(part in EXCLUDED_FILES for part in path.relative_to(root).parts)
    }


def _both_copies() -> "list[tuple[Path, Path]]":
    """(shared/both copy, Claude skill) pairs where the copy should follow the skill.

    A copy that carries `metadata.mirror-of` is a tracked rewrite, not a copy.
    """
    shared_both = SCRIPT_DIR / "claude" / "shared" / "both"
    skills = SCRIPT_DIR / "claude" / "skills"
    if not shared_both.is_dir():
        return []
    pairs = []
    for copy in sorted(shared_both.iterdir()):
        skill = skills / copy.name
        if not copy.is_dir() or not (skill / "SKILL.md").is_file():
            continue
        if (copy / "SKILL.md").is_file() and _frontmatter_value(copy / "SKILL.md", "mirror-of"):
            continue
        pairs.append((copy, skill))
    return pairs


def _staging_root() -> Path:
    # 同一個檔案系統才能 rename;放 .git 裡,清不掉的殘留也不會被當成設定推上去
    git_dir = SCRIPT_DIR / ".git"
    return git_dir if git_dir.is_dir() else SCRIPT_DIR


def refresh_shared_both_copies() -> "list[str]":
    """Re-copy each shared/both copy of a Claude skill from claude/skills.

    Projection applies shared/both after claude/skills, so a snapshot taken by
    `share` would shadow every later edit of the skill in Codex and
    Antigravity. Per-tool variants live in shared/codex and shared/agy and are
    left alone. The new copy is built aside and swapped in, so a failure
    leaves the old copy whole. Returns the names whose copy changed.
    """
    changed = []
    for copy, skill in _both_copies():
        rel = f"shared/both/{copy.name}"
        if any(p.is_symlink() or is_reparse_point(p) for p in (copy, skill)):
            log_warn(f"{rel} not refreshed: it or skills/{copy.name} is a link")
            continue
        if _skill_tree(copy) == _skill_tree(skill):
            continue
        staging = Path(tempfile.mkdtemp(prefix="acg-shared-", dir=_staging_root()))
        old = staging / "old"
        keep = False
        try:
            fresh = staging / "fresh"
            mirror_dir(skill, fresh)
            copy.rename(old)
            try:
                fresh.rename(copy)
            except OSError:
                try:
                    old.rename(copy)
                except OSError:
                    # 放不回去:舊副本只剩暫存區這一份,不能跟著刪
                    keep = True
                raise
            changed.append(copy.name)
        except (OSError, RuntimeError) as exc:
            if keep:
                log_warn(f"{rel} could not be restored; the old copy is in {tilde(old)}")
            else:
                log_warn(f"{rel} not refreshed, the old copy is kept: {exc}")
        finally:
            if not keep:
                shutil.rmtree(staging, ignore_errors=True)
                if staging.exists():
                    log_warn(f"leftover staging folder, delete it by hand: {tilde(staging)}")
    return changed


def check_shared_both_copies() -> int:
    """Warn about shared/both copies that lag their Claude skill.

    Projection applies shared/both after claude/skills, so a lagging copy is
    what Codex and Antigravity get. `push claude` re-copies it.
    """
    stale = 0
    for copy, skill in _both_copies():
        if _skill_tree(copy) != _skill_tree(skill):
            log_warn(
                f"shared copy behind: shared/both/{copy.name} — differs from "
                f"skills/{copy.name}; Codex and Antigravity get the shared copy"
            )
            print("    push claude to refresh it")
            stale += 1
    return stale


def check_shared_mirrors() -> None:
    lagging = check_shared_both_copies()
    shared_root = SCRIPT_DIR / "claude" / "shared"
    if not shared_root.is_dir():
        # 標題底下什麼都沒有,看起來像檢查沒跑
        log_info("No shared skill mirrors")
        return

    checked = 0
    stale = 0

    for skill_md in sorted(shared_root.glob("*/*/SKILL.md")):
        src_text = _frontmatter_value(skill_md, "mirror-of")
        if not src_text:
            continue
        src_hash = _frontmatter_value(skill_md, "mirror-hash")

        checked += 1
        rel = skill_md.relative_to(shared_root)
        rel_text = rel.as_posix()
        src_path = Path(
            src_text.replace("~", str(HOME), 1)
            if src_text.startswith("~")
            else src_text
        )

        if not src_path.is_file():
            log_warn(f"mirror source missing: {rel_text} ← {tilde(src_path)}")
            stale += 1
            continue

        cur_hash = _content_hash(src_path)
        if cur_hash.lower() != src_hash.lower():
            log_warn(
                f"mirror stale: {rel_text} — source changed: {tilde(src_path)}"
            )
            print(f"    update the copy, then set {CYAN}mirror-hash: {cur_hash}{NC}")  # noqa: S608 印給人看的訊息,不是 SQL
            print(
                "    if you just pulled another machine's config, run apply "
                "first — the local source may be the outdated side"
            )
            stale += 1

    if checked == 0 and lagging == 0:
        log_info("No shared skill mirrors")
    elif checked and stale == 0:
        log_success(f"All {checked} mirrored shared skills up to date")
