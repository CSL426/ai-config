"""Shared-skill mirror drift detection (metadata.mirror-of / mirror-hash)."""

import hashlib
import re
from pathlib import Path

from .console import CYAN, NC, log_info, log_success, log_warn
from .paths import HOME, SCRIPT_DIR, tilde
from .skills import SHARED_ITEMS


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


def _differs_from_skill(copy: Path, skill: Path) -> bool:
    names = {
        p.relative_to(root).as_posix()
        for root in (copy, skill)
        for p in root.rglob("*")
        if p.is_file() and p.relative_to(root).parts[0] in SHARED_ITEMS
    }
    for name in names:
        a, b = copy / name, skill / name
        if not (a.is_file() and b.is_file()) or _content_hash(a) != _content_hash(b):
            return True
    return False


def check_shared_both_copies() -> int:
    """Warn about shared/both copies that lag their Claude skill.

    Projection applies shared/both after claude/skills, so a lagging copy is
    what Codex and Antigravity get. `push claude` re-copies it.
    """
    shared_both = SCRIPT_DIR / "claude" / "shared" / "both"
    skills = SCRIPT_DIR / "claude" / "skills"
    if not shared_both.is_dir():
        return 0
    stale = 0
    for copy in sorted(shared_both.iterdir()):
        skill = skills / copy.name
        if not (copy / "SKILL.md").is_file() or not (skill / "SKILL.md").is_file():
            continue
        if _differs_from_skill(copy, skill):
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
