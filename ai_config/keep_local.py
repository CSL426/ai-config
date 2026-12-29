"""Soft apply: what only this machine has is folded into the stage before it is deployed.

Apply mirrors: a skill, agent, plugin switch or hook the repository does not
have is removed. Soft apply adds those to the staged copy first, so the same
code deploys them back unchanged and the preview, the consent list and
status all see one result. Shared content still wins where both have it.

"Only this machine has it" is not "the repository lacks it": the repository
may have dropped it since. The commit this machine last applied decides.
Something that was shared then, and is still as it was, was dropped and goes.
"""

import hashlib
import json
import os
import re
import stat
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import applied_state, memory_paths, paths
from .categories import includes
from .config import ConfigError, load_config
from .console import log_info, log_warn
from .frontmatter import sanitize_skill_frontmatter
from .fsops import is_excluded
from .paths import CLAUDE_MANAGED_DIRS, CLAUDE_VENDOR_SKILL_DIRS, tool_home
from .safety import is_reparse_point

MODES = ("hard", "soft")
SETTING = "apply_mode"
# 這幾塊是「名稱 → 值」的清單,一項一項併;其他鍵兩邊都有時整塊以共用版為準
_KEYED = ("enabledPlugins", "extraKnownMarketplaces", "skillOverrides", "mcpServers")
_LABELS = {
    "skills": "技能", "agents": "代理", "commands": "指令", "rules": "規則",
    "enabledPlugins": "外掛開關", "extraKnownMarketplaces": "外掛來源",
    "skillOverrides": "技能開關", "mcpServers": "MCP", "hooks": "hook",
}
_SHOWN = 6

Kept = dict[str, list[str]]


def mode() -> str:
    """How this machine applies when the command does not say."""
    value = load_config().get(SETTING, "hard")
    if value not in MODES:
        raise ConfigError(f"{SETTING} 只能是 {' 或 '.join(MODES)},現在是 {value!r}")
    return value


def is_soft(chosen: "str | None" = None) -> bool:
    return (chosen or mode()) == "soft"


# ─── what was shared when this machine last applied ───────────

class _Base:
    """The repository as this machine last matched it; empty when it never did.

    For Codex and agy a push moves the one file it gathers (``gathered``);
    everything else there only an apply writes, and has its own record.
    """

    def __init__(self, tool: str, *, gathered: bool = False) -> None:
        own = gathered or tool == "claude"
        recorded = applied_state.recorded_commits() if own else applied_state.projected_commits()
        self.commit = recorded.get(tool, "")
        listing = applied_state._git(
            "ls-tree", "-r", "-z", self.commit, "--", "claude/", f"{tool}/",
        ) if self.commit else ""
        if self.commit and listing is None:
            log_warn("上次套用的版本已經不在資料庫的歷史裡,分不出哪些是共用版刪掉的:這次多的都先留著")
        self.blobs: dict[str, str] = {}
        for entry in (listing or "").split("\0"):
            meta, _, path = entry.partition("\t")
            if path:
                self.blobs[path] = meta.split()[2]

    def text(self, *paths: str) -> str:
        """The first of these files that existed then."""
        found = next((path for path in paths if path in self.blobs), None)
        return (applied_state._git("show", f"{self.commit}:{found}") or "") if found else ""

    def same(self, path: str, live: Path) -> bool:
        """Whether the live file is still what was shared under that path."""
        return self.holds(path, live.read_bytes())

    def holds(self, path: str, content: bytes) -> bool:
        blob = self.blobs.get(path)
        if not blob:
            return False
        algorithm = "sha1" if len(blob) == 40 else "sha256"
        # Windows 的 checkout 可能是 CRLF,部署出去的檔也跟著是
        return any(
            hashlib.new(algorithm, b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest() == blob
            for data in (content, content.replace(b"\r\n", b"\n"))
        )


# ─── files ────────────────────────────────────────────────────

def _files(root: Path, *, vendor: bool = False) -> list[Path]:
    if not root.is_dir():
        return []
    found = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if path.is_symlink() or not path.is_file() or any(is_excluded(part) for part in relative.parts):
            continue
        if "__pycache__" in relative.parts or (not vendor and CLAUDE_VENDOR_SKILL_DIRS.intersection(relative.parts)):
            continue
        found.append(relative)
    return found


def _links(root: Path) -> list[Path]:
    return sorted(path.relative_to(root) for path in root.rglob("*") if path.is_symlink()) if root.is_dir() else []


def _copy(live: Path, stage: Path, relative: Path) -> None:
    import shutil

    (stage / relative).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(live / relative, stage / relative)
    # 暫存區用完要刪得掉:Windows 刪不掉唯讀檔
    (stage / relative).chmod((stage / relative).stat().st_mode | stat.S_IWUSR)


def _fold_claude_dir(name: str, live: Path, stage: Path, base: _Base, account: "set[str]") -> list[str]:
    """Keep the live-only files; a whole skill stays or goes as one."""
    extra = [path for path in _files(live) if not (stage / path).exists()]
    groups: dict[str, list[Path]] = {}
    for path in extra:
        top, *inside = path.parts
        whole = name == "skills" and inside and not (stage / top).exists()
        groups.setdefault(top if whole else path.as_posix(), []).append(path)
    kept = []
    for label, members in groups.items():
        # claude.ai 帳號已經同步的技能,apply 故意不留本機那份
        if label in account or all(base.same(f"claude/{name}/{path.as_posix()}", live / path) for path in members):
            continue
        for path in members:
            _copy(live, stage, path)
        kept.append(label)
    return kept


def _skill_places(tool: str) -> list[Path]:
    """The folder apply writes this tool's skills to, then the ones it will move in there first."""
    if tool == "codex":
        target, marker = paths.CODEX_CANONICAL_SKILLS, paths.CODEX_SKILLS_MIGRATION_MARKER
        others = [paths.CODEX_LEGACY_SKILLS]
    else:
        # Windows 以外,apply 寫的是 antigravity-cli/skills;平常是連結,是真資料夾時就寫進那裡
        target = paths.AGY_CANONICAL_SKILLS if paths.WINDOWS_MODE else paths.AGY_HOME / "skills"
        marker, others = paths.AGY_SKILLS_MIGRATION_MARKER, [paths.AGY_HOME / "skills", paths.AGY_LEGACY_SKILLS]
        if not target.exists():
            target = paths.AGY_CANONICAL_SKILLS
    found = [target]
    if not (target / marker).is_file():
        seen = {target.resolve()}
        for other in others:
            if other.is_dir() and not is_reparse_point(other) and other.resolve() not in seen:
                seen.add(other.resolve())
                found.append(other)
    return found


def _still_shared(tool: str, name: str, live: Path, base: _Base) -> bool:
    """Whether this file inside a Codex or agy skill is what the last apply wrote there."""
    from .pending_config import _skill_sources

    skill, _, inside = name.partition("/")
    for source in _skill_sources(tool):
        path = f"{source}{name}"
        if source == "claude/agents/":
            path = f"{source}{skill}.md"
            if inside != "SKILL.md":
                continue
        if path not in base.blobs:
            continue
        if inside != "SKILL.md":
            return base.same(path, live)
        # apply 部署時會改寫 SKILL.md 的檔頭,要拿改寫過的來比
        try:
            wrote = sanitize_skill_frontmatter(base.text(path), skill)
        except ValueError:
            return False
        return live.read_bytes().replace(b"\r\n", b"\n") == wrote.encode("utf-8")
    return False


def _fold_managed_skills(tool: str, stage: Path, base: _Base) -> list[str]:
    """Codex and agy already keep skills acg never wrote; this is about the ones it did."""
    from .skills import _holds_credential_files, managed_skill_orphans

    kept: list[str] = []
    shared = {path.name for path in stage.iterdir() if path.is_dir()} if stage.is_dir() else set()
    for root in _skill_places(tool):
        for skill in sorted(shared):
            for path in _files(root / skill, vendor=True):
                name = f"{skill}/{path.as_posix()}"
                if (stage / name).exists() or _still_shared(tool, name, root / name, base):
                    continue
                _copy(root, stage, Path(name))
                kept.append(name)
        # 資料庫拿掉的技能,apply 會整個刪;這台改過、或分不出來的,整個留下。
        # 資料庫一個技能都不剩時 stage 沒有這個資料夾,但 apply 照樣會清
        for orphan in managed_skill_orphans(stage, root):
            files = _files(root / orphan, vendor=True)
            untouched = all(
                _still_shared(tool, f"{orphan}/{path.as_posix()}", root / orphan / path, base) for path in files
            )
            # 登入檔不進 stage 也不進備份,刪了就救不回來:有的話整個技能都留
            if untouched and not _holds_credential_files(root / orphan):
                continue
            (stage / orphan).mkdir(parents=True, exist_ok=True)
            for path in files:
                _copy(root / orphan, stage / orphan, path)
            kept.append(orphan)
    return kept


def _fold_plugins(live: Path, stage: Path, base: _Base) -> list[str]:
    """agy's plugins/ is an exact mirror once the repository has one."""
    from .tools.agy import PLUGIN_REGENERABLE_DIRS

    kept: list[str] = []
    for path in _files(live, vendor=True) if stage.is_dir() else []:
        if PLUGIN_REGENERABLE_DIRS.intersection(path.parts) or (stage / path).exists():
            continue
        if base.same(f"claude/plugins/{path.as_posix()}", live / path):
            continue
        _copy(live, stage, path)
        if path.parts[0] not in kept:
            kept.append(path.parts[0])
    for path in _links(live) if stage.is_dir() else []:
        if PLUGIN_REGENERABLE_DIRS.intersection(path.parts) or os.path.lexists(stage / path):
            continue
        # apply 只收指向 plugins/ 裡面的相對連結,指到外面的它自己會停下來
        (stage / path).parent.mkdir(parents=True, exist_ok=True)
        (stage / path).symlink_to((live / path).readlink(), target_is_directory=(live / path).is_dir())
        if path.parts[0] not in kept:
            kept.append(path.parts[0])
    return kept


def _replaced(live: Path, stage: Path, base: _Base) -> list[str]:
    """Shared files this machine had changed itself; the shared version replaces them."""
    def own(path: Path) -> bytes:
        return _without_block(path.read_bytes().replace(b"\r\n", b"\n"))

    names = [Path(name) for name in ("CLAUDE.md", "keybindings.json", "statusline.sh")]
    names += [Path(name) / path for name in CLAUDE_MANAGED_DIRS for path in _files(stage / name)]
    changed = []
    for name in names:
        if not (live / name).is_file() or not (stage / name).is_file():
            continue
        if own(live / name) == own(stage / name) or base.same(f"claude/{name.as_posix()}", live / name):
            continue
        # CLAUDE.md 裡 acg 自己維護的區塊不算使用者改的
        if name.name == "CLAUDE.md" and own(live / name) == _without_block(base.text("claude/CLAUDE.md").encode()):
            continue
        changed.append(name.as_posix())
    return changed


def _replaced_projection(tool: str, live: Path, stage: Path, base: _Base) -> list[str]:
    """The same for Codex and agy, whose files come from claude/ under other names."""
    changed = []
    for path in _files(stage / "skills", vendor=True):
        found = next((root / path for root in _skill_places(tool) if (root / path).is_file()), None)
        if found is None or found.read_bytes() == (stage / "skills" / path).read_bytes():
            continue
        if not _still_shared(tool, path.as_posix(), found, base):
            changed.append(f"skills/{path.as_posix()}")
    others = [("rules", ("codex/rules", "claude/rules")), ("plugins", ("claude/plugins",))]
    for name, sources in others:
        changed += [
            f"{name}/{path.as_posix()}" for path in _files(stage / name, vendor=True)
            if (live / name / path).is_file()
            and (live / name / path).read_bytes() != (stage / name / path).read_bytes()
            and not any(base.same(f"{source}/{path.as_posix()}", live / name / path) for source in sources)
        ]
    agents = live / "AGENTS.md"
    # 連到 ~/.claude/CLAUDE.md 的那種,Claude 那邊已經算過
    if agents.is_file() and not agents.is_symlink() and (stage / "AGENTS.md").is_file():
        before = base.text("codex/AGENTS.md", "claude/CLAUDE.md").encode()
        ours, shared = (
            _without_block(path.read_bytes().replace(b"\r\n", b"\n")) for path in (agents, stage / "AGENTS.md")
        )
        if ours not in (shared, _without_block(before)):
            changed.append("AGENTS.md")
    return changed


def _without_block(text: bytes) -> bytes:
    begin, end = (mark.encode() for mark in (memory_paths.BLOCK_BEGIN, memory_paths.BLOCK_END))
    if begin in text and end in text:
        text = text[:text.index(begin)] + text[text.index(end) + len(end):]
    return text.strip()


# ─── JSON settings ────────────────────────────────────────────

def _parse(text: str, view: "Callable[[str], dict[str, object]]") -> dict:
    return view(text) if text.strip() else {}


def _hook_entries(document: dict) -> list[tuple[str, dict, dict]]:
    events = document.get("hooks")
    return [
        (event, row, entry)
        for event, rows in (events.items() if isinstance(events, dict) else [])
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and isinstance(row.get("hooks"), list)
        for entry in row["hooks"] if isinstance(entry, dict)
    ]


def fold_document(shared: dict, live: dict, base: dict) -> tuple[dict, Kept]:
    """The shared document plus what only ``live`` has and ``base`` did not share."""
    result = json.loads(json.dumps(shared))
    kept: Kept = {}
    for key, value in live.items():
        if key == "hooks":
            continue
        if key not in shared and key not in _KEYED:
            if key not in base or base[key] != value:
                result[key] = value
                kept.setdefault("設定", []).append(key)
            continue
        ours, before = shared.get(key, {}), base.get(key, {})
        if key not in _KEYED or not isinstance(value, dict) or not isinstance(ours, dict):
            continue
        for name, item in value.items():
            if name in ours or (isinstance(before, dict) and name in before and before[name] == item):
                continue
            result.setdefault(key, {})[name] = item
            kept.setdefault(_LABELS[key], []).append(name)

    def identity(event: str, row: dict, entry: dict) -> str:
        return json.dumps([event, {k: v for k, v in row.items() if k != "hooks"}, entry], sort_keys=True)

    known = {identity(*item) for document in (shared, base) for item in _hook_entries(document)}
    for event, row, entry in _hook_entries(live):
        if identity(event, row, entry) in known:
            continue
        result.setdefault("hooks", {}).setdefault(event, []).append({**row, "hooks": [entry]})
        kept.setdefault("hook", []).append(event)
    return result, kept


def _fold_json(stage: Path, live: Path, before: str, view: "Callable[[str], dict[str, object]]") -> Kept:
    if not stage.is_file() or not live.is_file():
        return {}
    shared = view(stage.read_text(encoding="utf-8-sig"))
    try:
        ours = _parse(live.read_text(encoding="utf-8-sig"), view)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{live} 讀不懂,沒辦法留下這台的設定:{exc}") from exc
    result, kept = fold_document(shared, ours, _parse(before, view))
    if kept:
        stage.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return kept


def _plain(text: str) -> dict[str, object]:
    value = json.loads(text.lstrip("\ufeff"))
    if not isinstance(value, dict):
        raise TypeError("設定檔的最外層必須是物件")
    return value


# ─── Codex config.toml ────────────────────────────────────────

_HEADER = re.compile(r"^\s*\[")
_KEY = re.compile(r"""^\s*((?:[A-Za-z0-9_-]+|"[^"]*"|'[^']*')(?:\s*\.\s*(?:[A-Za-z0-9_-]+|"[^"]*"|'[^']*'))*)\s*=""")


@dataclass
class _Table:
    header: str
    path: tuple[str, ...]
    array: bool
    statements: "dict[str, str]"

    def lines(self) -> list[str]:
        return ["", self.header, *self.statements.values()]


def _header_path(header: str) -> tuple[str, ...]:
    """The dotted name in a table header, quoted parts unquoted."""
    value: Any = tomllib.loads(header)
    path = []
    while value:
        if isinstance(value, list):
            value = value[0]
        if not isinstance(value, dict) or not value:
            break
        name, value = next(iter(value.items()))
        path.append(name)
    return tuple(path)


def _tables(text: str) -> list[_Table]:
    """Each table with its statements as written, multi-line values whole; the first is the top level."""
    tables = [_Table("", (), False, {})]
    pending: list[str] = []
    for line in text.splitlines():
        if not pending:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if _HEADER.match(line):
                header = line.strip()
                tables.append(_Table(header, _header_path(header), header.startswith("[["), {}))
                continue
        pending.append(line)
        statement = "\n".join(pending)
        try:
            tomllib.loads(statement)
        except tomllib.TOMLDecodeError:
            continue
        key = _KEY.match(statement)
        if key:
            tables[-1].statements[key.group(1)] = statement
        pending = []
    if pending:
        raise ValueError(f"Codex 的 config.toml 有讀不懂的地方:{pending[0]}")
    return tables


def _units(tables: list[_Table]) -> list[tuple[tuple[str, ...], list[_Table]]]:
    """Named entries with their sub-tables: one MCP server, one plugin, one array item.

    Each stays, goes or is replaced as a whole. Taking single keys from both
    sides would build an entry neither side has, such as a server with one
    machine's command and the other's arguments.
    """
    units: list[tuple[tuple[str, ...], list[_Table]]] = []
    arrays: tuple[str, ...] = ()
    for table in tables:
        inside = arrays and table.path[:len(arrays)] == arrays and len(table.path) > len(arrays)
        if inside:
            units[-1][1].append(table)
            continue
        arrays = table.path if table.array else ()
        if table.array:
            units.append((table.path, [table]))
        elif len(table.path) > 1:
            root = table.path[:2]
            found = next((unit for unit in units if unit[0] == root and not unit[1][0].array), None)
            if found:
                found[1].append(table)
            else:
                units.append((root, [table]))
    return units


def fold_codex(shared: str, live: str, base: str) -> tuple[str, list[str]]:
    """The shared config.toml plus the entries and keys only ``live`` has."""
    from .tools import codex

    declared = codex.declared_marketplaces(shared)
    ours, before = _tables(shared), _tables(base)
    theirs = _tables(codex.filter_codex_config(live, declared=declared))
    lines = shared.rstrip("\n").splitlines()
    kept: list[str] = []

    taken = {root for root, unit in _units(ours) if not unit[0].array}
    # 陣列的項目沒有名字,只能整筆比內容:共用版已有的不重複加,它刪掉的不留
    known = [[table.lines() for table in unit] for _, unit in _units(ours) + _units(before)]
    for root, unit in _units(theirs):
        written = [table.lines() for table in unit]
        if root in taken or written in known:
            continue
        for part in written:
            lines += part
        kept.append(unit[0].header)

    top: list[str] = []
    for table in theirs:
        # 只有 [tui] 這種一般表格才一個鍵一個鍵併
        if table.array or len(table.path) > 1:
            continue
        match = next((other for other in ours if other.path == table.path and not other.array), None)
        old = next((other.statements for other in before if other.path == table.path and not other.array), {})
        extra = {
            key: text for key, text in table.statements.items()
            if key not in (match.statements if match else {}) and old.get(key) != text
        }
        if not extra:
            continue
        kept += [f"{table.header} {key}".strip() for key in extra]
        if not table.path:
            top = list(extra.values())
        elif match:
            at = next(i for i, line in enumerate(lines) if line.strip() == match.header)
            lines[at + 1:at + 1] = extra.values()
        else:
            lines += ["", table.header, *extra.values()]
    if not kept:
        return shared, []
    result = "\n".join([*top, *lines]) + "\n"
    tomllib.loads(result)  # 併出來的檔 Codex 讀不懂,寧可整個停下,也不要寫出去
    return result, kept


# ─── entry points ─────────────────────────────────────────────

def fold(tool: str, stage: Path, *, category: str = "all") -> tuple[Kept, list[str]]:
    """Add this machine's own items to the stage: (what was kept, shared files that replace local edits)."""
    live, base = tool_home(tool), _Base(tool)
    kept: Kept = {}
    replaced: list[str] = []

    def add(found: Kept) -> None:
        for label, names in found.items():
            if names:
                kept.setdefault(label, []).extend(names)

    if tool == "claude":
        from .tools import claude

        account = set(claude.skills_left_out(stage)) if includes(category, "skills") else set()
        replaced = _replaced(live, stage, base)
        for name in CLAUDE_MANAGED_DIRS:
            # 共用版整個資料夾都沒有時,apply 本來就不碰
            if (stage / name).is_dir():
                add({_LABELS[name]: _fold_claude_dir(name, live / name, stage / name, base, account)})
        add(_fold_json(stage / "settings.json", live / "settings.json",
                       base.text("claude/settings.json"), claude.shared_claude_settings))
        add(_fold_json(stage / "mcp.json", live / "mcp.json", base.text("claude/mcp.json"), _plain))
        return kept, replaced

    # push 會收集的那個檔,對齊到哪是另外記的(pending_config._GATHERED)
    gathered = _Base(tool, gathered=True)
    replaced = _replaced_projection(tool, live, stage, base)
    if includes(category, "skills"):
        add({_LABELS["skills"]: _fold_managed_skills(tool, stage / "skills", base)})
    if tool == "agy":
        from .tools import agy

        add(_fold_json(stage / "settings.json", live / "settings.json",
                       gathered.text("agy/settings.json"), agy.shared_agy_settings))
        add(_fold_json(stage / "mcp_config.json", live / "mcp_config.json",
                       base.text("agy/mcp_config.json", "claude/mcp.json"), _plain))
        add({"外掛": _fold_plugins(live / "plugins", stage / "plugins", base)})
    elif (stage / "config.toml").is_file() and (live / "config.toml").is_file():
        text, names = fold_codex(
            (stage / "config.toml").read_text(encoding="utf-8-sig"),
            (live / "config.toml").read_text(encoding="utf-8-sig"),
            gathered.text("codex/config.toml").lstrip("\ufeff"),
        )
        if names:
            (stage / "config.toml").write_text(text, encoding="utf-8", newline="\n")
        add({"設定": names})
    return kept, replaced


def _listed(names: list[str]) -> str:
    shown = "、".join(names[:_SHOWN])
    return shown + (f" 等 {len(names)} 個" if len(names) > _SHOWN else "")


def report(tool: str, kept: Kept, replaced: list[str]) -> None:
    for label, names in kept.items():
        log_info(f"{tool} 這台保留的{label}:{_listed(names)}")
    if replaced:
        log_info(f"{tool} 這台改過、會換成共用版的檔(舊的在備份裡):{_listed(replaced)}")


def fold_all(stages: "dict[str, Path]", *, category: str = "all") -> None:
    for tool, stage in stages.items():
        report(tool, *fold(tool, stage, category=category))


def fingerprint(tools: "list[str]") -> str:
    """Everything soft apply reads on this machine, to see whether it changed since."""
    digest = hashlib.sha256()
    for tool in tools:
        home = tool_home(tool)
        roots = [home / name for name in CLAUDE_MANAGED_DIRS] if tool == "claude" else [
            *_skill_places(tool), home / "plugins",
        ]
        singles = ("settings.json", "mcp.json", "mcp_config.json", "config.toml", "CLAUDE.md")
        for path in [home / name for name in singles] + [root / name for root in roots for name in _files(root)]:
            if path.is_file():
                digest.update(f"{path.as_posix()}\0".encode() + hashlib.sha256(path.read_bytes()).digest())
        for root in roots:
            for name in _links(root):
                digest.update(f"{(root / name).as_posix()}\0{(root / name).readlink()}".encode())
    return digest.hexdigest()
