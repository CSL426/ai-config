"""What an apply would install that can run, or that loosens a permission.

The data repository reaches every machine, so a script, hook or MCP server
added on one of them (or by an agent working there) used to be installed on
all the others by the next apply without anyone seeing it. apply lists those
here and installs nothing until the person at the machine agrees; text such
as rules and skill instructions still applies without a question.

The desktop app shows the same list in its preview, where the confirm button
is the agreement.
"""

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from . import herdr, paths
from .categories import includes
from .cli import _stdin_can_answer
from .console import BOLD, NC, confirm, log_error, log_info, log_success, log_warn
from .localsettings import parse_settings, read_settings
from .safety import SECRET_PATTERN

KINDS = {
    "script": "會執行的程式檔",
    "hook": "會自動執行的 hook",
    "command": "會執行指令的設定",
    "mcp": "MCP 伺服器",
    "plugin": "外掛與外掛來源",
    "permission": "可能放寬的權限",
}
TOOL_NAMES = {"claude": "Claude Code", "codex": "Codex", "agy": "Antigravity", "herdr": "Herdr"}
ADDED, CHANGED, REMOVED = "新增", "修改", "移除"
ACCEPT_FLAG = "--accept"

_SHOWN_FILES = 8
_SHOWN_TEXT = 400

_SCRIPT_SUFFIXES = frozenset({
    ".py", ".pyw", ".pyz", ".sh", ".bash", ".zsh", ".fish", ".awk", ".ps1", ".psm1", ".bat",
    ".cmd", ".vbs", ".wsf", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx",
    ".rb", ".pl", ".php", ".lua", ".go", ".r", ".applescript", ".scpt", ".ipynb",
    ".exe", ".com", ".msi", ".dll", ".so", ".dylib", ".jar", ".wasm",
})
_SCRIPT_NAMES = frozenset({"makefile", "justfile", "dockerfile", "package.json"})
# shebang、ELF、Windows 執行檔、Mach-O(含通用格式)
_SCRIPT_MAGIC = (
    b"#!", b"\x7fELF", b"MZ", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe",
)

# 這些事件的 hook 會擋下動作,拿掉一個就是少一道防護
_GUARD_EVENTS = frozenset({"PreToolUse", "PermissionRequest"})
_COMMAND_KEYS = frozenset({"command", "cmd", "args", "exec", "run", "script"})
_COMMAND_SETTING = re.compile(r"(Helper|AuthRefresh|CredentialExport|Command)$")
_PERMISSION_SETTING = re.compile(
    r"skip|bypass|dangerous|unsafe|allow|trust|approv|permission|sandbox|review|^disable",
    re.IGNORECASE,
)
_PERMISSION_KEYS = frozenset({"apps", "enableAllProjectMcpServers"})
# 清單:多出來的才是放寬;另一種是少掉的才是
_ALLOW_LISTS = frozenset({"enabledMcpjsonServers", "allowedHttpHookUrls", "httpHookAllowedEnvVars"})
_DENY_LISTS = frozenset({"disabledMcpjsonServers"})
_RANKS: "dict[str, dict[object, int]]" = {
    "approval_policy": {"untrusted": 0, None: 1, "on-request": 1, "on-failure": 2, "never": 3},
    "sandbox_mode": {None: 0, "read-only": 0, "workspace-write": 1, "danger-full-access": 2},
}
_ASKING_MODES = frozenset({"", "default", "plan", "manual"})

_FRONTMATTER_KEY = re.compile(r"""^["']?([A-Za-z][\w-]*)["']?\s*:(.*)$""")
_TOOL_RULE = re.compile(r"""[^\s,()\[\]"']+(?:\([^)]*\))?""")
_INLINE_COMMAND = re.compile(r"!`([^`]+)`")
_COMMAND_BLOCK = re.compile(r"^\s*```!\s*\n(.*?)^\s*```", re.MULTILINE | re.DOTALL)


@dataclass(frozen=True)
class Item:
    kind: str
    title: str
    change: str
    tool: str
    details: tuple[str, ...] = ()
    # 內容的指紋:畫面上看起來一樣、內容不同的,也要算不同
    digest: str = ""


def _hash(value: object) -> str:
    data = value if isinstance(value, bytes) else json.dumps(
        value, sort_keys=True, ensure_ascii=False, default=str,
    ).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _shown(value: object) -> str:
    """One line for the screen: no control characters, no credentials, no hidden tail."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    masked = SECRET_PATTERN.sub(b"***", text.encode("utf-8", "replace")).decode("utf-8", "replace")
    # 資料庫來的字不能帶終端機控制碼,否則清單可以被它自己改寫
    line = "".join(char if char.isprintable() else " " for char in masked)
    line = " ".join(line.split())
    if len(line) > _SHOWN_TEXT:
        return f"{line[:_SHOWN_TEXT]}…(後面還有 {len(line) - _SHOWN_TEXT} 個字)"
    return line


# ─── files ───────────────────────────────────────────────────

def _is_script(path: Path, content: bytes) -> bool:
    if path.suffix.lower() in _SCRIPT_SUFFIXES or path.name.lower() in _SCRIPT_NAMES:
        return True
    if content.startswith(_SCRIPT_MAGIC):
        return True
    # 掛在 /mnt/c 的資料庫每個檔案都有執行權限,所以有副檔名的不看權限
    return not path.suffix and os.name == "posix" and bool(path.stat().st_mode & 0o111)


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except PermissionError:
        # Windows 會把先建好、後來才有目標的目錄連結記成檔案連結,stat 一律拒絕。
        # 連結只能指向同一棵樹裡面,目錄的內容會在它自己的位置列出來
        if path.is_symlink() and (path.parent / os.readlink(path)).is_dir():
            return False
        raise


def _files(root: Path) -> "Iterator[tuple[Path, Path]]":
    def fail(error: OSError) -> None:
        raise error

    # rglob 遇到讀不了的項目會默默跳過同一層剩下的目錄,清單就會少列;os.walk 讀不了就停下來
    if root.is_dir():
        found = [Path(folder, name) for folder, _, names in os.walk(root, onerror=fail) for name in names]
        for path in sorted(found):
            if _is_file(path):
                yield path, path.relative_to(root)


def _live_bytes(path: Path) -> "bytes | None":
    return path.read_bytes() if _is_file(path) else None


def _group(relative: Path) -> str:
    parts = relative.parts
    if len(parts) < 2:
        return relative.as_posix()
    if parts[0] == "skills" and len(parts) > 2:
        return f"技能 {parts[1]}"
    if parts[0] == "plugins":
        return "外掛檔案 " + "/".join(parts[1:-1][:3] or parts[1:])
    return relative.as_posix()


def _script_items(tool: str, changed: "Iterable[tuple[Path, Path, bytes, bool]]") -> list[Item]:
    groups: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
    for path, relative, content, is_new in changed:
        in_plugin = relative.parts[0] == "plugins"
        # 外掛的 JSON 會宣告 hook 和 MCP 伺服器,跟程式檔一樣要看
        if not (_is_script(path, content) or (in_plugin and path.suffix.lower() == ".json")):
            continue
        title = _group(relative)
        name = relative.as_posix()
        if name == title:
            name = ""
        elif relative.parts[0] == "skills":
            name = Path(*relative.parts[2:]).as_posix()
        elif in_plugin:
            name = Path(*relative.parts[1:]).as_posix()
        key = ("plugin" if in_plugin else "script", title, ADDED if is_new else CHANGED)
        groups.setdefault(key, []).append((name, _hash(content)))
    return [
        Item(kind, _shown(title), change, tool,
             tuple(_shown(name) for name, _ in files if name), _hash(files))
        for (kind, title, change), files in groups.items()
    ]


def _skill_roots(tool: str) -> list[Path]:
    if tool == "claude":
        return [paths.CLAUDE_HOME / "skills"]
    if tool == "codex":
        return [paths.CODEX_CANONICAL_SKILLS, paths.CODEX_LEGACY_SKILLS]
    return [paths.AGY_CANONICAL_SKILLS, paths.AGY_HOME / "skills", paths.AGY_LEGACY_SKILLS]


def _live_path(tool: str, relative: Path) -> Path:
    """Where this staged file lives now; skills may still be in a tool's older folder."""
    if relative.parts[0] != "skills" or len(relative.parts) < 2:
        return paths.tool_home(tool) / relative
    inside = Path(*relative.parts[1:])
    roots = _skill_roots(tool)
    root = next((root for root in roots if (root / inside.parts[0]).exists()), roots[0])
    return root / inside


def _file_items(tool: str, stage: Path) -> list[Item]:
    from .tools.agy import PLUGIN_REGENERABLE_DIRS

    scripts: list[tuple[Path, Path, bytes, bool]] = []
    found: list[Item] = []
    for path, relative in _files(stage):
        if relative.as_posix() in _DOCUMENTS or (
            relative.parts[0] == "plugins" and PLUGIN_REGENERABLE_DIRS.intersection(relative.parts)
        ):
            continue
        content = path.read_bytes()
        live = _live_bytes(_live_path(tool, relative))
        if content == live:
            continue
        scripts.append((path, relative, content, live is None))
        if tool == "claude" and path.suffix.lower() == ".md":
            found += _markdown_items(relative, content, live or b"")
        if tool == "codex" and path.suffix == ".rules":
            before = (live or b"").decode("utf-8", "replace").splitlines()
            added = [line.strip() for line in content.decode("utf-8", "replace").splitlines()
                     if line.strip() and not line.strip().startswith("#") and line not in before]
            found.append(Item(
                "permission", f"Codex 的指令規則 {_shown(relative.name)}",
                ADDED if live is None else CHANGED, tool,
                tuple(_shown(line) for line in added), _hash(content),
            ))
    return _script_items(tool, scripts) + found


# ─── front matter and commands inside skills, agents, commands ──

def _frontmatter(text: str) -> dict[str, str]:
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    found: dict[str, str] = {}
    key = ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        match = _FRONTMATTER_KEY.match(line)
        if match:
            key = match.group(1)
            found[key] = match.group(2).strip()
        elif key:
            found[key] += "\n" + line
        elif line.strip() and not line.lstrip().startswith("#"):
            # 整段寫成 {hooks: …} 這種認不出欄位的,當成 hook 給人看,不能放過
            key = "hooks"
            found[key] = line
    return found


def _inline_commands(text: str) -> list[str]:
    return [match.strip() for pattern in (_INLINE_COMMAND, _COMMAND_BLOCK)
            for match in pattern.findall(text)]


def _markdown_items(relative: Path, content: bytes, live: bytes) -> list[Item]:
    """Claude Code reads hooks, MCP servers, pre-approved tools and commands out of these."""
    folder = relative.parts[0]
    if folder not in ("skills", "agents", "commands") or (
        folder == "skills" and relative.name.lower() != "skill.md"
    ):
        return []
    text, before = (data.decode("utf-8", "replace") for data in (content, live))
    fields, old = _frontmatter(text), _frontmatter(before)
    title = _shown(_group(relative))
    found = []

    def add(kind: str, what: str, key: str, details: "Iterable[str]") -> None:
        found.append(Item(kind, f"{title} 的{what}", CHANGED if old.get(key) else ADDED, "claude",
                          tuple(_shown(line) for line in details), _hash(fields.get(key, ""))))

    for key, kind, what in (("hooks", "hook", " hook"), ("mcpServers", "mcp", " MCP 伺服器")):
        value = fields.get(key, "")
        if value.strip() and value != old.get(key, ""):
            add(kind, what, key, [line for line in value.splitlines() if line.strip()])
    known = set(_TOOL_RULE.findall(old.get("allowed-tools", "")))
    # 清單寫法每行開頭的 - 不是工具
    rules = [rule for rule in _TOOL_RULE.findall(fields.get("allowed-tools", ""))
             if rule != "-" and rule not in known]
    if rules:
        add("permission", "免確認工具", "allowed-tools", rules)
    mode = fields.get("permissionMode", "").strip("\"' ")
    if mode != old.get("permissionMode", "").strip("\"' ") and mode not in _ASKING_MODES:
        add("permission", "權限模式", "permissionMode", [mode])
    commands = [cmd for cmd in _inline_commands(text) if cmd not in _inline_commands(before)]
    if folder != "agents" and commands:
        found.append(Item("command", f"{title} 載入時執行", CHANGED if live else ADDED, "claude",
                          tuple(_shown(cmd) for cmd in commands), _hash(commands)))
    return found


# ─── settings documents ──────────────────────────────────────

def _table(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _hook_entries(hooks: object) -> "dict[str, tuple[str, str]]":
    """Every handler by what makes it the same one: event, matcher and what it runs."""
    found: dict[str, tuple[str, str]] = {}
    for event, rows in _table(hooks).items():
        for row in rows if isinstance(rows, list) else [rows]:
            matcher = str(_table(row).get("matcher") or "")
            entries = _table(row).get("hooks")
            for entry in entries if isinstance(entries, list) else [row]:
                same = {key: value for key, value in _table(entry).items()
                        if key not in ("statusMessage", "timeout")} or entry
                what = next((_table(entry)[key] for key in ("command", "url", "prompt")
                             if _table(entry).get(key)), entry)
                label = f"{event}{f' [{matcher}]' if matcher else ''}：{_shown(what)}"
                found[_hash([event, matcher, same])] = (str(event), label)
    return found


def _hook_items(tool: str, old: object, new: object) -> list[Item]:
    before, after = _hook_entries(old), _hook_entries(new)
    return [
        Item("hook", label, ADDED, tool, digest=key)
        for key, (_, label) in after.items() if key not in before
    ] + [
        Item("permission", f"會擋下動作的 hook {label}", REMOVED, tool, digest=key)
        for key, (event, label) in before.items() if key not in after and event in _GUARD_EVENTS
    ]


def _mcp_items(tool: str, old: object, new: object) -> list[Item]:
    before = _table(old)
    found = []
    for name, server in _table(new).items():
        was = before.get(name)
        config = _table(server)
        if server == was or config.get("enabled") is False:
            continue
        args = config.get("args")
        line = " ".join(str(part) for part in (
            config.get("command") or config.get("url") or config.get("serverUrl") or "",
            *(args if isinstance(args, list) else []),
        )).strip()
        details = [_shown(line or server)]
        if isinstance(was, dict):
            keys = sorted(key for key in was.keys() | config.keys() if was.get(key) != config.get(key))
            details.append("改了 " + "、".join(_shown(key) for key in keys))
        found.append(Item("mcp", _shown(name), ADDED if was is None else CHANGED, tool,
                          tuple(details), _hash(server)))
    return found


def _plugin_items(tool: str, old: object, new: object) -> list[Item]:
    def enabled(value: object) -> bool:
        return bool(value.get("enabled", True) if isinstance(value, dict) else value)

    before = _table(old)
    return [
        Item("plugin", _shown(name), "啟用", tool, digest=_hash(value))
        for name, value in _table(new).items()
        if enabled(value) and not (name in before and enabled(before[name]))
    ]


def _marketplace_items(tool: str, old: object, new: object) -> list[Item]:
    before = _table(old)
    return [
        Item("plugin", f"外掛來源 {_shown(name)}", CHANGED if name in before else ADDED, tool,
             (_shown(_table(value).get("source", value)),), _hash(value))
        for name, value in _table(new).items() if value != before.get(name)
    ]


def _commands(value: object, *, named: bool = False) -> list[str]:
    """Every string stored where a command goes, however deep."""
    if isinstance(value, dict):
        return [line for key, item in value.items()
                for line in _commands(item, named=str(key).lower() in _COMMAND_KEYS)]
    if isinstance(value, list):
        return [line for item in value for line in _commands(item, named=named)]
    return [value] if named and isinstance(value, str) and value else []


def _loosens(key: str, old: object, new: object) -> bool:
    if key in _RANKS:
        ranks = _RANKS[key]
        try:
            return ranks[new] > ranks[old]
        except (KeyError, TypeError):
            return True
    if all(value is None or isinstance(value, bool) for value in (old, new)):
        # sandbox 和 disableXxx 開著才是防護;其餘(skip、allow…)關著才是
        guard = "sandbox" in key.lower() or (key.startswith("disable") and key != "disableAllHooks")
        return bool(old) and not new if guard else bool(new) and not old
    return True


def _setting_items(tool: str, old: dict, new: dict, prefix: str = "") -> list[Item]:
    found = _hook_items(tool, _without_state(old.get("hooks")), _without_state(new.get("hooks")))
    for key in ("mcpServers", "mcp_servers"):
        found += _mcp_items(tool, old.get(key), new.get(key))
    for key in ("enabledPlugins", "plugins"):
        found += _plugin_items(tool, old.get(key), new.get(key))
    for key in ("extraKnownMarketplaces", "marketplaces"):
        found += _marketplace_items(tool, old.get(key), new.get(key))
    for name, profile in _table(new.get("profiles")).items():
        found += _setting_items(
            tool, _table(_table(old.get("profiles")).get(name)), _table(profile), f"profiles.{name}.",
        )
    found += _plain_items(tool, _table(old.get("features")), _table(new.get("features")), f"{prefix}features.")
    return found + _plain_items(tool, old, new, prefix)


_HANDLED = frozenset({
    "hooks", "mcpServers", "mcp_servers", "enabledPlugins", "plugins", "extraKnownMarketplaces",
    "marketplaces", "profiles", "features", "projects",
})


def _without_state(hooks: object) -> dict:
    # Codex 把信任紀錄放在 [hooks.state],不是 hook
    return {key: value for key, value in _table(hooks).items() if key != "state"}


def _plain_items(tool: str, old: dict, new: dict, prefix: str) -> list[Item]:
    found = []
    for key in sorted((old.keys() | new.keys()) - _HANDLED):
        was, value = old.get(key), new.get(key)
        if was == value:
            continue
        title = _shown(f"{prefix}{key}")
        change = REMOVED if key not in new else CHANGED if key in old else ADDED
        if key in _ALLOW_LISTS or key in _DENY_LISTS:
            more, less = (value, was) if key in _ALLOW_LISTS else (was, value)
            names = [name for name in (more if isinstance(more, list) else [])
                     if name not in (less if isinstance(less, list) else [])]
            if names:
                found.append(Item("permission", title, change, tool,
                                  tuple(_shown(name) for name in names), _hash(value)))
            continue
        named = bool(_COMMAND_SETTING.search(key))
        known = _commands(was, named=named)
        commands = [line for line in _commands(value, named=named) if line not in known]
        if commands:
            found.append(Item("command", title, change, tool,
                              tuple(_shown(line) for line in commands), _hash(value)))
        elif (key in _PERMISSION_KEYS or _PERMISSION_SETTING.search(key)) and _loosens(key, was, value):
            before = "沒有設定" if key not in old else _shown(was)
            after = "沒有設定" if key not in new else _shown(value)
            found.append(Item("permission", title, change, tool, (f"{before} → {after}",), _hash(value)))
    return found


def _unreadable(tool: str, name: str, content: bytes) -> list[Item]:
    # 讀不懂就沒辦法說裡面沒有會執行的東西
    return [Item("command", f"{name} 讀不懂,看不出會執行什麼", CHANGED, tool, digest=_hash(content))]


def _json_items(tool: str, name: str, after: str, live: Path) -> list[Item]:
    try:
        new = parse_settings(after, name)
    except (TypeError, ValueError):
        content = after.encode("utf-8")
        return [] if _live_bytes(live) == content else _unreadable(tool, name, content)
    try:
        old = parse_settings(read_settings(live), name) if live.is_file() else {}
    except (TypeError, ValueError):
        old = {}
    return _setting_items(tool, old, new)


def _toml(content: "str | None") -> "dict | None":
    try:
        return tomllib.loads((content or "").lstrip("\ufeff"))
    except tomllib.TOMLDecodeError:
        return None


def _toml_items(tool: str, name: str, after: str, before: "str | None") -> list[Item]:
    new = _toml(after)
    if new is None:
        return [] if after == before else _unreadable(tool, name, after.encode("utf-8"))
    return _setting_items(tool, _toml(before) or {}, new)


_DOCUMENTS = frozenset({"settings.json", "mcp.json", "mcp_config.json", "config.toml"})


def _document_items(tool: str, stage: Path) -> list[Item]:
    from .tools import agy, claude, codex

    home = paths.tool_home(tool)
    found = []
    settings = stage / "settings.json"
    if settings.is_file():
        final = claude.final_settings if tool == "claude" else agy.final_settings
        found += _json_items(tool, "settings.json", final(settings, home / "settings.json"),
                             home / "settings.json")
    for name in ("mcp.json", "mcp_config.json"):
        if (stage / name).is_file():
            found += _json_items(tool, name, read_settings(stage / name), home / name)
    config, live = stage / "config.toml", home / "config.toml"
    if config.is_file():
        found += _toml_items(tool, "config.toml", codex.final_config(config, live),
                             live.read_text(encoding="utf-8") if live.is_file() else None)
    return found


# ─── shared hooks and Herdr ──────────────────────────────────

def shared_hook_items(tools: "Iterable[str]") -> list[Item]:
    """Codex's and Antigravity's hook files, which apply writes outside the staged tree.

    acg's own notices are left out: they come with the program, not from
    the data repository, and name this machine's launcher.
    """
    from . import shared_hooks
    from .remember_hosts import _load_agy_hooks

    found = []
    selected = [tool for tool in ("codex", "agy") if tool in tools]
    hooks = shared_hooks.load_all() if selected else []
    for tool in selected:
        reached = [hook for hook in hooks if not hook.unsupported(tool)]
        if tool == "codex":
            documents = [shared_hooks._read_json(home / "hooks.json")
                         for home in shared_hooks.codex_homes()]
            pending = [
                hook for hook in reached
                if any(_shared_entry(hook) not in _hook_entries(document.get("hooks"))
                       for document in documents)
            ]
            for document in documents:
                wanted = shared_hooks.codex_document(document, shared_hooks.projected_hooks())
                found += _dropped_guards(tool, document, wanted)
        else:
            installed = _load_agy_hooks()
            pending = [
                hook for hook in reached
                if f"{shared_hooks.AGY_PREFIX}{hook.name}" not in installed
                or shared_hooks._read_json(shared_hooks._snapshot_dir() / f"{hook.name}.json")
                != shared_hooks._snapshot(hook)
            ]
        for hook in pending:
            entry = {hook.event: [shared_hooks._row(shared_hooks.handler(hook), hook.matcher)]}
            found += _hook_items(tool, {}, entry)
    return found


def _shared_entry(hook) -> str:
    from . import shared_hooks

    row = shared_hooks._row(shared_hooks.codex_handler(hook), hook.matcher)
    return next(iter(_hook_entries({hook.event: [row]})))


def _dropped_guards(tool: str, document: dict, wanted: dict) -> list[Item]:
    from .shared_hooks import MARKER

    # Windows 上指令帶著內容的 hash,改了定義就像換了一個;同名的還在就不算拿掉
    kept = set(re.findall(re.escape(MARKER) + r"[^\"\\]+", json.dumps(wanted, ensure_ascii=False)))
    gone = {
        event: [row for row in rows if isinstance(row, dict) and not any(
            str(_table(entry).get("statusMessage")) in kept for entry in row.get("hooks") or []
        )]
        for event, rows in _table(document.get("hooks")).items() if isinstance(rows, list)
    }
    return [item for item in _hook_items(tool, gone, wanted.get("hooks")) if item.change == REMOVED]


def _herdr_items(change: "herdr.Apply | None") -> list[Item]:
    if change is None:
        return []
    found = []
    if change.writes_config and change.new_config is not None:
        before = change.old_config.decode("utf-8", "replace") if change.old_config is not None else None
        found += _toml_items("herdr", "Herdr config.toml",
                             change.new_config.decode("utf-8", "replace"), before)
    for action in change.actions:
        plugin = action.plugin
        if not action.install and not plugin.enabled:
            continue
        source = plugin.source + (f"@{plugin.ref}" if plugin.ref else "")
        found.append(Item("plugin", _shown(plugin.id), "安裝" if action.install else "啟用",
                          "herdr", (_shown(source),), _hash([source, plugin.enabled])))
    found += [
        Item("hook", f"Herdr integration {_shown(item.label)}", "安裝", "herdr", digest=_hash(item.target))
        for item in change.integrations if item.state == "not installed"
    ]
    return found


# ─── the list, and the question ──────────────────────────────

def collect(
    tools: list[str], stages: "dict[str, Path]", *, category: str,
    herdr_change: "herdr.Apply | None" = None, hook_tools: "list[str] | None" = None,
) -> list[Item]:
    """Everything this apply would add or change that can run. Reads only.

    `hook_tools` are the tools whose shared hooks are rewritten, when more than `tools`.
    """
    found: list[Item] = []
    for tool in tools:
        found += _file_items(tool, stages[tool])
        found += _document_items(tool, stages[tool])
    if includes(category, "settings"):
        found += shared_hook_items(tools if hook_tools is None else hook_tools)
    found += _herdr_items(herdr_change)
    return list(dict.fromkeys(found))


def code(items: "Iterable[Item]") -> str:
    """Names exactly this list, contents included; any change gives another code."""
    rows = sorted([item.kind, item.title, item.change, item.tool, *item.details, item.digest]
                  for item in items)
    return _hash(rows)[:10]


def rows(items: "Iterable[Item]") -> list[dict]:
    """For showing: the same thing going to several tools is one row."""
    merged: dict[tuple, list[str]] = {}
    for item in items:
        key = (item.kind, item.title, item.change, item.details)
        tools = merged.setdefault(key, [])
        name = TOOL_NAMES[item.tool]
        if name not in tools:
            tools.append(name)
    order = list(KINDS)
    return [
        {"kind": kind, "label": KINDS[kind], "title": title, "change": change,
         "tools": tools, "details": list(details)}
        for (kind, title, change, details), tools in sorted(
            merged.items(), key=lambda pair: order.index(pair[0][0])
        )
    ]


def _print(items: list[Item]) -> None:
    print()
    log_warn("這次會裝上能執行的東西,或放寬權限。看過再決定:")
    label = ""
    for row in rows(items):
        if row["label"] != label:
            label = row["label"]
            print(f"\n  {BOLD}{label}{NC}")
        print(f"    - {row['title']}({row['change']},{'、'.join(row['tools'])})")
        details = row["details"]
        if row["kind"] == "script" and details:
            more = len(details) - _SHOWN_FILES
            print(f"        {'、'.join(details[:_SHOWN_FILES])}" + (f",還有 {more} 個" if more > 0 else ""))
        else:
            for line in details:
                print(f"        {line}")
    print()


def take_accept(args: list[str]) -> "tuple[list[str], str | None]":
    """Split ``--accept <code>`` (or ``--accept=<code>``) out of a command's arguments."""
    rest: list[str] = []
    found = None
    remaining = iter(args)
    for token in remaining:
        name, equals, value = token.partition("=")
        if name != ACCEPT_FLAG:
            rest.append(token)
            continue
        value = value if equals else next(remaining, "")
        if found is not None or not value or value.startswith("-"):
            raise ValueError(f"{ACCEPT_FLAG} 後面要接一個代碼,而且只能給一次")
        found = value
    return rest, found


def agree(items: list[Item], *, accept: "str | None" = None) -> bool:
    """Show the list and get a yes for it; nothing is written before that.

    --yes does not reach this question: it is how an agent runs pull,
    apply and push on its own, which is the case this list exists for.
    With nobody at a terminal the list gets a code instead of a wait, and
    the code fits only the list it was printed under.
    """
    if not items:
        return True
    _print(items)
    expected = code(items)
    if accept is not None:
        if accept.strip().lower() == expected:
            log_success(f"{ACCEPT_FLAG} {expected} 與這份清單相符,開始套用")
            return True
        log_error(f"{ACCEPT_FLAG} {_shown(accept)} 不是這份清單的代碼,內容可能在你看過之後變了")
    if _stdin_can_answer():
        if confirm("要裝上這些嗎?(y/N) ", forceable=False):
            return True
        log_info("沒有套用,什麼都沒有改")
        return False
    log_warn("這裡沒有終端機可以回答,所以什麼都沒有改(--yes 不會替這一題回答)")
    log_info(f"看過清單、同意之後,在同一個指令後面加上 {ACCEPT_FLAG} {expected} 再跑一次")
    log_info("由 AI 代跑時:先把清單給使用者看,他同意了才能加這個代碼")
    return False
