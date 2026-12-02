"""Codex CLI: config.toml filter/merge, staging projection, init, apply.
Only manages Codex-specific files; shared content is projected from claude/."""

import os
import re
import shlex
import shutil
import uuid
from pathlib import Path

from ..categories import includes
from ..console import log_error, log_header, log_info, log_success, log_warn
from ..fsops import (
    copy_file_to_stage,
    first_existing_file,
    merge_missing_tree,
    overlay_dir_to_stage,
)
from ..paths import (
    CLAUDE_HOME,
    CODEX_CANONICAL_SKILLS,
    CODEX_HOME,
    CODEX_LEGACY_SKILLS,
    CODEX_SKILLS_MIGRATION_MARKER,
    CODEX_VENDOR_SKILL_DIRS,
    NATIVE_WINDOWS,
    SCRIPT_DIR,
    claude_source_dir,
    tilde,
)
from ..safety import (
    assert_managed_paths_safe,
    assert_safe_write_target,
    codex_agents_shared_target,
    is_reparse_point,
)
from ..skills import (
    apply_managed_skills,
    project_agents_to_skills,
    reconcile_managed_skills,
    retire_legacy_skills,
    sync_shared_skills,
    sync_skills,
)

_PROJECTS_HEADER = re.compile(r"^\[projects\.")
# Codex 出貨時自帶的外掛(documents、pdf、browser、visualize…)由 Codex 本身在
# 啟動時寫進 config.toml,版本不同內容就不同;跟 [projects.*] 一樣屬於機器本地,
# 不進 repo、apply 時原樣保留,否則 Codex 寫回 → apply 刪掉 → 永遠報漂移。
CODEX_MANAGED_MARKETPLACES = ("openai-bundled", "openai-primary-runtime")
# OpenAI 自己的精選目錄,每台 Codex 都有,不必 `marketplace add`;這裡的外掛照常同步
CODEX_CURATED_MARKETPLACES = ("openai-curated",)
_PLUGIN_HEADER = re.compile(r'^\[plugins\."([^"]*)"\]', re.MULTILINE)
# marketplace 區塊帶的是這台機器上的絕對路徑(cache 目錄),
# 同步到別台只會指向不存在的位置,所以和 [projects.*] 一樣不進 repo。
_MARKETPLACE_HEADER = re.compile(r"^\[marketplaces\.")
# hook 信任記錄以本機路徑為鍵,別台同步過來的只會是不存在的路徑
_HOOK_STATE_HEADER = re.compile(r"^\[hooks\.state(\]|\.)")
# Codex 自己寫的介面狀態:新模型提示顯示過幾次、做過哪些模型遷移。
# 不是設定,同步過去只會讓每次 status 都冒出差異
_UI_STATE_HEADER = re.compile(r"^\[(tui\.model_availability_nux|notice\.model_migrations)\]")
# Codex 在 Windows 上自己寫的 [windows](sandbox = "unelevated" 這類),依這台
# 能不能提權而定。不留著的話 apply 刪掉、Codex 寫回,status 永遠多一條差異
_WINDOWS_HEADER = re.compile(r"^\[windows(\]|\.)")
# Codex Desktop 啟動時自己寫的:node_repl 指向這台的 runtime 執行檔、pipe 名稱
# 每次不同;[desktop] 是 App 的介面偏好。同步到沒有 Desktop 的機器只會啟動報錯,
# 而且兩台各寫各的,data 庫的 config.toml 就一直衝突
_DESKTOP_HEADER = re.compile(r"^\[(desktop|mcp_servers\.node_repl)(\]|\.)")
# 跟設定混在同一個區塊裡的狀態旗標:[tui] 還有 status_line 這種真正的偏好
_MACHINE_LOCAL_TABLE_KEYS = {"tui": {"screen_reader_detection_done"}}
_TABLE_NAME = re.compile(r"^\[([A-Za-z0-9_.-]+)\]\s*$")
_ANY_HEADER = re.compile(r"^\[")


def declared_marketplaces(repo_text: str) -> frozenset:
    """Marketplaces whose plugins sync: OpenAI's curated one, and those the
    repository's own codex/config.toml already has plugins from.

    [marketplaces.*] never reaches the repository, so a plugin block there is
    the only sign that every machine is expected to have that marketplace.
    """
    return frozenset(CODEX_CURATED_MARKETPLACES) | {
        key.rsplit("@", 1)[-1]
        for key in _PLUGIN_HEADER.findall(repo_text)
        if "@" in key
    }


def is_machine_local_plugin(key: str, declared: frozenset) -> bool:
    """A plugin this machine added on its own, or one Codex ships itself.

    A plugin from a marketplace only this machine added (`codex plugin
    marketplace add ...`) would be enabled on machines that never installed
    it, and its marketplace block, which says where it lives, stays here.
    """
    marketplace = key.rsplit("@", 1)[-1] if "@" in key else ""
    return marketplace in CODEX_MANAGED_MARKETPLACES or (
        bool(marketplace) and marketplace not in declared
    )


def _is_machine_local_header(line: str, declared: frozenset) -> bool:
    plugin = _PLUGIN_HEADER.match(line)
    return bool(
        _PROJECTS_HEADER.match(line)
        or (plugin and is_machine_local_plugin(plugin.group(1), declared))
        or _MARKETPLACE_HEADER.match(line)
        or _HOOK_STATE_HEADER.match(line)
        or _UI_STATE_HEADER.match(line)
        or _WINDOWS_HEADER.match(line)
        or _DESKTOP_HEADER.match(line)
    )
_TOP_LEVEL_ASSIGNMENT = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=")
# 模型與思考強度是每台自己挑的,常常只是為了問一個問題臨時切換;跟 Claude
# 的 model 一樣不同步,否則一台的臨時選擇會被收集回去再套到別台
_MACHINE_LOCAL_TOP_LEVEL_KEYS = {"notify", "model", "model_reasoning_effort"}


def _top_level_machine_local_statements(text: str) -> list[str]:
    statements: list[str] = []
    in_table = False
    for line in text.splitlines():
        if _ANY_HEADER.match(line):
            in_table = True
        match = None if in_table else _TOP_LEVEL_ASSIGNMENT.match(line)
        if match and match.group(1) in _MACHINE_LOCAL_TOP_LEVEL_KEYS:
            statements.append(line)
    return statements


def _insert_top_level_statements(text: str, statements: list[str]) -> str:
    if not statements:
        return text
    lines = text.rstrip("\n").splitlines()
    table_index = next(
        (index for index, line in enumerate(lines) if _ANY_HEADER.match(line)),
        len(lines),
    )
    root = lines[:table_index]
    tables = lines[table_index:]
    while root and root[-1] == "":
        root.pop()
    while tables and tables[0] == "":
        tables.pop(0)
    merged = root + statements
    if tables:
        merged += ["", *tables]
    return "\n".join(merged) + "\n"


def filter_codex_config(text: str, *, declared: frozenset) -> str:
    """Remove machine-local settings, [projects.*] and machine-local plugin blocks.

    `declared` is declared_marketplaces() of the repository's config: plugins
    from any other marketplace stay on the machine that has them.
    """
    out: list[str] = []
    skip = False
    in_table = False
    table = ""
    for line in text.splitlines():
        if _is_machine_local_header(line, declared):
            skip = True
            in_table = True
            continue
        if _ANY_HEADER.match(line):
            skip = False
            in_table = True
            named = _TABLE_NAME.match(line)
            table = named.group(1) if named else ""
        match = _TOP_LEVEL_ASSIGNMENT.match(line)
        if match and not in_table and match.group(1) in _MACHINE_LOCAL_TOP_LEVEL_KEYS:
            continue
        if match and in_table and match.group(1) in _MACHINE_LOCAL_TABLE_KEYS.get(table, ()):
            continue
        if not skip:
            out.append(line)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out) + "\n"


def _write_config(
    target: Path,
    content: str,
    source_stat: os.stat_result,
) -> None:
    target.write_text(content, encoding="utf-8", newline="\n")
    os.utime(
        target,
        ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns),
    )


# 只該出現在最上層的設定。寫進 [hooks.state."…"] 底下就會被忽略並每次啟動警告
_TOP_LEVEL_ONLY = {
    "model", "model_reasoning_effort", "personality",
    "approvals_reviewer", "service_tier",
}
_HOOK_ENTRY = re.compile(r'^\[hooks\.state\."(.+)"\]\s*$')


def _hook_file_missing(key: str) -> bool:
    """Whether a hook-trust key names a hooks file absent from this machine.

    Keys are "<path to hooks.json>:<event>:<n>:<n>" for project hooks and
    "<plugin>@<marketplace>:..." for plugin hooks; only the former name a
    file that can be checked.
    """
    path, sep, _ = key.partition(".json:")
    if not sep or "@" in path.split("/")[0]:
        return False
    path += ".json"
    if not (path.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", path)):
        return False
    return not os.path.exists(path)


def _tidy_hook_trust(lines: list[str]) -> list[str]:
    """Drop trust for hook files this machine lacks, and settings misplaced under it.

    Earlier syncs left another machine's entries here; once hook trust
    became local, apply preserved them as this machine's own.
    """
    out: list[str] = []
    dropping = False
    in_hook = False
    for line in lines:
        if _ANY_HEADER.match(line):
            entry = _HOOK_ENTRY.match(line)
            in_hook = bool(entry) or line.strip() == "[hooks.state]"
            dropping = bool(entry) and _hook_file_missing(entry.group(1))
        if dropping:
            continue
        match = _TOP_LEVEL_ASSIGNMENT.match(line)
        if in_hook and match and match.group(1) in _TOP_LEVEL_ONLY:
            continue
        out.append(line)
    return out


def merge_codex_config(source_text: str, target_text: str) -> str:
    """Replace shared settings while preserving machine-local target values."""
    declared = declared_marketplaces(source_text)
    machine_local = _top_level_machine_local_statements(target_text)
    projects: list[str] = []
    in_projects = False
    for line in target_text.splitlines():
        if _is_machine_local_header(line, declared):
            in_projects = True
            projects.append(line)
            continue
        if _ANY_HEADER.match(line):
            in_projects = False
            continue
        if in_projects:
            projects.append(line)

    projects = _tidy_hook_trust(projects)
    result = filter_codex_config(source_text, declared=declared).rstrip("\n")
    result = _insert_table_statements(result, _table_machine_local_statements(target_text))
    block = "\n".join(projects).rstrip("\n")
    if block:
        result += "\n" + block
    return _insert_top_level_statements(result + "\n", machine_local)


def _table_machine_local_statements(text: str) -> dict:
    """Machine-local keys that live inside an ordinary table, by table name."""
    found: dict = {}
    table = ""
    for line in text.splitlines():
        if _ANY_HEADER.match(line):
            named = _TABLE_NAME.match(line)
            table = named.group(1) if named else ""
            continue
        match = _TOP_LEVEL_ASSIGNMENT.match(line)
        if table and match and match.group(1) in _MACHINE_LOCAL_TABLE_KEYS.get(table, ()):
            found.setdefault(table, []).append(line)
    return found


def _insert_table_statements(text: str, statements: dict) -> str:
    """Put each kept key back under its own table, creating the table if gone."""
    if not statements:
        return text
    lines = text.splitlines()
    for table, kept in statements.items():
        header = f"[{table}]"
        index = next((i for i, line in enumerate(lines) if line.strip() == header), None)
        if index is None:
            lines += ["", header, *kept]
        else:
            lines[index + 1:index + 1] = kept
    return "\n".join(lines)


def stage_projection(dst: Path, *, category: str = "all") -> None:
    src = SCRIPT_DIR / "codex"
    claude_src = claude_source_dir()
    dst.mkdir(parents=True, exist_ok=True)

    if includes(category, "settings"):
        instruction_source = first_existing_file(src / "AGENTS.md", claude_src / "CLAUDE.md")
        if instruction_source is not None:
            copy_file_to_stage(instruction_source, dst / "AGENTS.md")

        copy_file_to_stage(src / "config.toml", dst / "config.toml")
        overlay_dir_to_stage(claude_src / "rules", dst / "rules")
        overlay_dir_to_stage(src / "rules", dst / "rules")
    if includes(category, "skills"):
        project_agents_to_skills(claude_src / "agents", dst / "skills")
        if (src / "skills").is_dir():
            sync_skills(src / "skills", dst / "skills")
        if (claude_src / "skills").is_dir():
            sync_skills(claude_src / "skills", dst / "skills")
        sync_shared_skills("codex", dst / "skills")


def preflight_init() -> bool:
    src = CODEX_HOME
    dst = SCRIPT_DIR / "codex"

    if not src.is_dir():
        log_error(f"Codex config directory not found: {src}")
        return False


    assert_managed_paths_safe(src, ("config.toml",), ())
    assert_managed_paths_safe(dst, ("config.toml",), ())
    return True


def init() -> bool:
    log_header("Init Codex")
    if not preflight_init():
        return False
    src = CODEX_HOME
    dst = SCRIPT_DIR / "codex"

    if (src / "config.toml").is_file():
        dst.mkdir(parents=True, exist_ok=True)
        source = src / "config.toml"
        target = dst / "config.toml"
        source_stat = source.stat()
        stored = target.read_text(encoding="utf-8-sig") if target.is_file() else ""
        filtered = filter_codex_config(
            source.read_text(encoding="utf-8-sig"),
            declared=declared_marketplaces(stored),
        )
        _write_config(target, filtered, source_stat)
        log_success("config.toml (filtered, no machine-local settings)")

    log_info("Skipping shared files (projected from claude/ during apply)")
    log_success("Codex init complete")
    return True


def prepare_codex_canonical_skills() -> None:
    canonical = CODEX_CANONICAL_SKILLS
    legacy = CODEX_LEGACY_SKILLS
    marker = canonical / CODEX_SKILLS_MIGRATION_MARKER
    canonical.mkdir(parents=True, exist_ok=True)
    if not legacy.is_dir() or is_reparse_point(legacy):
        return
    if not marker.is_file():
        # Codex installs .system itself and version-checks it against a marker, so
        # migrating that tree only strands a stale copy where Codex never reads.
        migrated = merge_missing_tree(
            legacy,
            canonical,
            "legacy Codex skills",
            exclude_dir_names=CODEX_VENDOR_SKILL_DIRS,
        )
        assert_safe_write_target(marker)
        marker.write_text("migrated\n", encoding="utf-8", newline="\n")
        if migrated:
            log_warn(f"Migrated legacy Codex skills into: {canonical}")
    # Codex 新舊兩個目錄都會讀,搬完不收掉舊的,同一個技能就載入兩份
    retire_legacy_skills(legacy, "Codex")


def _link_to_claude_md(staged: Path, destination: Path) -> bool:
    """Make ~/.codex/AGENTS.md a link to ~/.claude/CLAUDE.md, when nothing is lost.

    A copy goes stale between applies: an edit to CLAUDE.md reaches Codex
    only at the next apply. One machine had the link by hand since April; the
    others had copies. Linked only when CLAUDE.md already holds
    what this apply writes: from then on, writes go through the link into
    CLAUDE.md, and this apply's backup was taken before the link existed.
    Any doubt (a linked ~/.claude, an unreadable file) keeps the copy.
    """
    claude_md = CLAUDE_HOME / "CLAUDE.md"
    if (
        is_reparse_point(CLAUDE_HOME)
        or is_reparse_point(claude_md)
        or not claude_md.is_file()
    ):
        return False
    try:
        same = claude_md.read_bytes() == staged.read_bytes()
    except OSError:
        return False
    if not same:
        log_info(
            "AGENTS.md is copied, not linked: ~/.claude/CLAUDE.md differs from the "
            "repository. Apply claude first to share one file"
        )
        return False
    # 每次用沒人用過的名字:固定名字可能剛好是別人的檔案,先刪就毀了它
    temporary = destination.with_name(f".AGENTS.md.acg-link-{uuid.uuid4().hex}")
    try:
        os.symlink(claude_md, temporary)
        # 先建在旁邊再整個換掉:中途失敗時原本的 AGENTS.md 還在
        os.replace(temporary, destination)
    except OSError as exc:
        try:
            if os.path.lexists(temporary):
                temporary.unlink()
        except OSError:
            pass
        _explain_link_failure(destination, claude_md, exc)
        return False
    return True


def _explain_link_failure(destination: Path, claude_md: Path, exc: OSError) -> None:
    # 不擋 apply:照舊複製,只說明怎麼自己建(或交給 AI 建)。路徑要跳脫,
    # 照貼的指令不能被路徑裡的特殊字元改掉意思
    log_warn(f"Could not link {tilde(destination)} to {tilde(claude_md)} ({exc}); copied instead")
    if NATIVE_WINDOWS:
        def quoted(path: Path) -> str:
            return "'" + str(path).replace("'", "''") + "'"

        log_info(
            "Windows needs Developer Mode (Settings > System > For developers) or an "
            "elevated PowerShell for links: New-Item -ItemType SymbolicLink -Force "
            f"-Path {quoted(destination)} -Target {quoted(claude_md)}"
        )
    else:
        log_info(
            f"To share one file: ln -sf {shlex.quote(str(claude_md))} "
            f"{shlex.quote(str(destination))}"
        )


def apply_internal(src: Path, dst: Path, *, category: str = "all") -> None:
    if includes(category, "skills"):
        prepare_codex_canonical_skills()

    if includes(category, "settings"):
        if (src / "AGENTS.md").is_file():
            agents_destination = dst / "AGENTS.md"
            shared_target = codex_agents_shared_target(agents_destination)
            if shared_target is not None:
                if (SCRIPT_DIR / "codex" / "AGENTS.md").is_file():
                    raise RuntimeError(
                        "Refusing to apply Codex-specific AGENTS.md through the "
                        "shared Claude instructions link"
                    )
                shutil.copy2(src / "AGENTS.md", shared_target)
                log_success("AGENTS.md (shared with ~/.claude/CLAUDE.md)")
            elif not (SCRIPT_DIR / "codex" / "AGENTS.md").is_file() and _link_to_claude_md(
                src / "AGENTS.md", agents_destination
            ):
                log_success("AGENTS.md (now a link to ~/.claude/CLAUDE.md, one file for both)")
            else:
                shutil.copy2(src / "AGENTS.md", agents_destination)
                log_success("AGENTS.md")

        if (src / "config.toml").is_file():
            dst.mkdir(parents=True, exist_ok=True)
            source = src / "config.toml"
            target = dst / "config.toml"
            source_stat = source.stat()
            if target.is_file():
                merged = merge_codex_config(
                    source.read_text(encoding="utf-8"),
                    target.read_text(encoding="utf-8"),
                )
                _write_config(target, merged, source_stat)
                log_success(
                    "config.toml (merged, preserved [projects.*], [windows], "
                    "Codex Desktop tables and machine-local plugins)"
                )
            else:
                text = source.read_text(encoding="utf-8")
                filtered = filter_codex_config(text, declared=declared_marketplaces(text))
                _write_config(target, filtered, source_stat)
                log_success("config.toml (fresh copy, filtered machine-local settings)")

        # rules/ merged overlay (rsync -aL, no deletion)
        if (src / "rules").is_dir():
            overlay_dir_to_stage(src / "rules", dst / "rules")
            log_success("rules/")

    if includes(category, "skills"):
        if (src / "skills").is_dir():
            apply_managed_skills(src / "skills", CODEX_CANONICAL_SKILLS)
            log_success("skills/")
        reconcile_managed_skills(src / "skills", CODEX_CANONICAL_SKILLS)
