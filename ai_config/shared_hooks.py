"""Hooks written once, in Claude Code's format, and projected into Codex and Antigravity.

A skill in claude/skills/ reaches all three tools; a hook in Claude Code's
settings.json reached only Claude Code, so a "whenever I push" rule
silently skipped the other two. A shared hook lives as a definition in
the data repository and apply writes it into each tool's own hooks file.

Codex takes Claude Code's format as it is. Antigravity groups its hooks
under named entries, sends a different payload without the tool's
output, and can only add context before the model's next step; its
entries go through `__agy-hook`, which adapts both directions. See
docs/shared-hooks-spec.md.
"""

import contextlib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from . import codex_hook_trust, memory_paths
from .hooks import PREFIX, _strip

MARKER = f"{PREFIX}共用 "
TARGETS = ("both", "codex", "agy")
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# command/timeout/statusMessage 另外存;這些選項照原樣帶著走,其他的不接受
CARRIED_OPTIONS = frozenset({"async", "once", "if", "shell"})

CODEX_EVENTS = frozenset({
    "PreToolUse", "PermissionRequest", "PostToolUse", "PreCompact", "PostCompact",
    "SessionStart", "SessionEnd", "UserPromptSubmit", "SubagentStart", "SubagentStop",
    "PostModelRequest",
})
# Antigravity 擋工具的回應格式沒有文件,PreToolUse 投過去會擋不住,所以不接
AGY_EVENTS = frozenset({"PostToolUse", "SessionStart", "UserPromptSubmit"})
# Antigravity 沒有 UserPromptSubmit,最接近的是 PreInvocation,但它在每個模型步驟前都會跑。
# 注入的內容只活一步,所以每步都要給;hook 本身一則訊息只跑一次(見 _prompt_reply)
AGY_EVENT_NAMES = {"UserPromptSubmit": "PreInvocation"}
AGY_TOOL_EVENTS = frozenset({"PostToolUse"})
# Claude Code 的工具名 → Antigravity 的;只轉接 shell,其他工具的 payload 沒有對應
AGY_TOOLS = {"Bash": "run_command"}
AGY_PREFIX = "acg-"
AGY_INJECT = "acg-inject"
_RESERVED = frozenset({"inject"})
# acg 自己投影給 Codex、Antigravity 的開場提醒;定義不能用這兩個名字。
# 不放進 _RESERVED:轉接器靠 valid_name 認快照,放進去它們就跑不了
_BUILTIN = {"acg-notices-codex": "codex", "acg-notices-agy": "agy"}
# 額度用完自動換帳號:看 Codex 的 PostModelRequest(用完時不會有 Stop)
_QUOTA = "acg-quota-codex"
# agy 設定與 Windows 轉接器的快照都以名稱為鍵,不同事件不能同名。
_SIDEBAR = {
    "acg-sidebar-codex-start": ("codex", "SessionStart"),
    "acg-sidebar-codex-model": ("codex", "PostModelRequest"),
    "acg-sidebar-agy-start": ("agy", "SessionStart"),
    "acg-sidebar-agy-prompt": ("agy", "UserPromptSubmit"),
}
_NOTICES = "__agent-notices"
_ADAPTER = "__agy-hook"
_AGY_ADAPTER_SECONDS = 10


class DefinitionError(ValueError):
    """A definition in the data repository that cannot be projected as written."""


@dataclass(frozen=True)
class SharedHook:
    name: str
    event: str
    command: str
    matcher: str = ""
    timeout: int = 60
    to: str = "both"
    # 原本的 statusMessage(unshare 時還原)與 async、once 這類選項
    label: str = ""
    options: dict = field(default_factory=dict, compare=False, hash=False)

    def reaches(self, tool: str) -> bool:
        return tool == "claude" or self.to in ("both", tool)

    def agy_matcher(self) -> "str | None":
        parts = self.matcher.split("|") if self.matcher else []
        if not parts or not all(part in AGY_TOOLS for part in parts):
            return None
        return "|".join(AGY_TOOLS[part] for part in parts)

    def unsupported(self, tool: str) -> str:
        """Why this hook does not reach that tool; empty when it does."""
        if not self.reaches(tool):
            return "沒有分享給它"
        if tool == "codex" and self.event not in CODEX_EVENTS:
            return f"Codex 沒有 {self.event} 事件"
        if tool == "agy":
            if self.event not in AGY_EVENTS:
                return f"Antigravity 這裡只接 {', '.join(sorted(AGY_EVENTS))}"
            if self.event in AGY_TOOL_EVENTS and self.agy_matcher() is None:
                return "Antigravity 只轉接 matcher 為 Bash 的 hook"
            if self.options:
                return f"Antigravity 不支援 {', '.join(sorted(self.options))}"
        return ""


# ─── definitions in the data repository ──────────────────────

def definitions_dir() -> Path:
    from . import paths

    return paths.SCRIPT_DIR / "claude" / "shared-hooks"


def valid_name(name: str) -> bool:
    return bool(_NAME.match(name)) and name not in _RESERVED


def _parse(path: Path) -> SharedHook:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise DefinitionError(f"共用 hook 定義讀不了:{path}({exc})") from exc
    if not isinstance(data, dict):
        raise DefinitionError(f"共用 hook 定義不是物件:{path}")
    event, command = data.get("event"), data.get("command")
    if not isinstance(event, str) or not event or not isinstance(command, str) or not command:
        raise DefinitionError(f"共用 hook 定義缺 event 或 command:{path}")
    timeout = data.get("timeout", 60)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
        raise DefinitionError(f"共用 hook 定義的 timeout 不是正整數:{path}")
    to = data.get("to", "both")
    if to not in TARGETS:
        # 默默當成 both 會投到使用者沒選的工具
        raise DefinitionError(f"共用 hook 定義的 to 只能是 {'|'.join(TARGETS)}:{path}")
    options = data.get("options", {})
    if not isinstance(options, dict) or set(options) - CARRIED_OPTIONS:
        allowed = ", ".join(sorted(CARRIED_OPTIONS))
        raise DefinitionError(f"共用 hook 定義的 options 只能有 {allowed}:{path}")
    return SharedHook(
        name=path.stem, event=event, command=command,
        matcher=str(data.get("matcher") or ""), timeout=timeout, to=to,
        label=str(data.get("label") or ""), options=options,
    )


def _definition_paths() -> list[Path]:
    root = definitions_dir()
    if not root.is_dir():
        return []
    return [
        path for path in sorted(root.glob("*.json"))
        if valid_name(path.stem) and not is_builtin(path.stem) and not path.is_symlink()
    ]


def load_all() -> list[SharedHook]:
    """Every definition; a broken one stops projection rather than unprojecting it.

    Skipping it would strip the copies already in each tool and project
    the rest, removing that hook everywhere without a word.
    """
    return [_parse(path) for path in _definition_paths()]


def builtin_hooks() -> list[SharedHook]:
    """Machine-specific hooks, including SessionStart notices while memory is on.

    Claude hears them from the memory-entry hook; the other two had no
    hook of acg's at all, so a failed nightly push or an old binary went
    unsaid there. The command is this machine's launcher, so these are
    built here, never kept as definitions in the data repository.
    """
    from . import hooks as claude_hooks

    try:
        on = claude_hooks.installed(claude_hooks.read_settings(), claude_hooks.MEMORY_ENTRY)
    except (OSError, RuntimeError, ValueError):
        on = False
    notices = [
        SharedHook(name=name, event="SessionStart", command=_acg_command(_NOTICES, tool),
                   timeout=15, to=tool)
        for name, tool in _BUILTIN.items()
    ] if on else []
    return notices + _quota_hooks() + _sidebar_hooks()


def _sidebar_hooks() -> list[SharedHook]:
    from .agent_sidebar import find_herdr

    if not find_herdr():
        return []
    # 跟額度換帳號同一個門檻：舊版 Codex 不一定認得 PostModelRequest
    model_hooks = _codex_has_model_hooks()
    return [
        SharedHook(name=name, event=event, command=_acg_command("__agent-sidebar", tool),
                   timeout=10, to=tool)
        for name, (tool, event) in _SIDEBAR.items()
        if event != "PostModelRequest" or model_hooks
    ]


def is_sidebar(name: str) -> bool:
    return name in _SIDEBAR


def _quota_hooks() -> list[SharedHook]:
    """Codex's automatic account switch, where it can work: two accounts and /proc.

    switch_account reads the old account from the process environment,
    which needs /proc; a machine with one account has nothing to switch to.
    """
    from . import keepalive_runner, pane_agents
    from .codex_quota import HOOK_COMMAND

    if _windows() or not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
        return []
    try:
        homes = keepalive_runner.codex_homes()
    except OSError:
        return []
    if len(homes) < 2 or not _codex_has_model_hooks():
        return []
    return [SharedHook(name=_QUOTA, event="PostModelRequest",
                       command=_acg_command(HOOK_COMMAND), timeout=10, to="codex")]


# PostModelRequest 確認存在的最舊版本(0.177.4 驗證過);更舊的 Codex 不一定認得這個事件
_MODEL_HOOKS_SINCE = (0, 177)


def _codex_has_model_hooks() -> bool:
    import shutil

    from .autoupdate import _version

    binary = shutil.which("codex")
    if binary is None:
        return False
    parts = re.findall(r"\d+", _version([binary]))[:2]
    return len(parts) == 2 and tuple(int(x) for x in parts) >= _MODEL_HOOKS_SINCE


def is_quota(name: str) -> bool:
    """acg's own Codex account switch, which follows the accounts, not the memory hook."""
    return name == _QUOTA


def is_builtin(name: str) -> bool:
    """One of acg's own hooks: shown beside the definitions, never unshared."""
    return name in _BUILTIN or is_quota(name) or is_sidebar(name)


def projected_hooks() -> list[SharedHook]:
    """What Codex and Antigravity get: the definitions plus acg's own notices."""
    return load_all() + builtin_hooks()


def load_readable() -> "tuple[list[SharedHook], list[str]]":
    """For listings: what loads, and why each of the others does not."""
    found, broken = [], []
    for path in _definition_paths():
        try:
            found.append(_parse(path))
        except DefinitionError as exc:
            broken.append(str(exc))
    return found, broken


def definition_path(name: str) -> Path:
    if not valid_name(name) or is_builtin(name):
        reserved = ", ".join(sorted({*_RESERVED, *_BUILTIN, _QUOTA, *_SIDEBAR}))
        raise ValueError(f"名稱只能用小寫英數與 . _ -,且不能是 {reserved}:{name}")
    path = definitions_dir() / f"{name}.json"
    memory_paths.assert_plain_path(path, directory=False)
    return path


def write_definition(hook: SharedHook) -> Path:
    path = definition_path(hook.name)
    data: dict = {"event": hook.event, "command": hook.command, "matcher": hook.matcher,
                  "timeout": hook.timeout, "to": hook.to}
    if hook.label:
        data["label"] = hook.label
    if hook.options:
        data["options"] = hook.options
    path.parent.mkdir(parents=True, exist_ok=True)
    memory_paths._write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return path


def delete_definition(name: str) -> bool:
    path = definition_path(name)
    if not path.is_file():
        return False
    path.unlink()
    return True


# ─── Claude Code ─────────────────────────────────────────────

def _is_shared(entry: object, name: str = "") -> bool:
    if not isinstance(entry, dict):
        return False
    message = str(entry.get("statusMessage", ""))
    return message == f"{MARKER}{name}" if name else message.startswith(MARKER)


def handler(hook: SharedHook) -> dict:
    return {
        "type": "command", "command": hook.command, "timeout": hook.timeout,
        **hook.options, "statusMessage": f"{MARKER}{hook.name}",
    }


def _windows() -> bool:
    return os.name == "nt"


def codex_handler(hook: SharedHook) -> dict:
    """Codex on Windows runs a hook through PowerShell or cmd, whose `bash` may
    be WSL's launcher: the script path then reached Linux with its backslashes
    eaten and the hook failed silently. There it goes through acg, which runs
    the snapshot in Git Bash, the way Antigravity's adapter already does."""
    entry = handler(hook)
    if _windows():
        # 指令帶著快照的 hash:定義一改,Codex 的信任就指向新快照
        entry["command"] = _acg_command(
            _ADAPTER, "--run", hook.name, _digest(hook), windows=True,
        )
        entry["timeout"] = hook.timeout + _AGY_ADAPTER_SECONDS
    return entry


def plain_handler(hook: SharedHook) -> dict:
    """The hook as it was before it was shared, for unshare."""
    entry = {"type": "command", "command": hook.command, "timeout": hook.timeout, **hook.options}
    if hook.label:
        entry["statusMessage"] = hook.label
    return entry


def _row(entry: dict, matcher: str) -> dict:
    row: dict = {"hooks": [entry]}
    if matcher:
        row["matcher"] = matcher
    return row


def _with_hooks(document: dict, hooks: list[SharedHook], tool: str) -> dict:
    """Claude Code's hooks shape, this tool's shared entries replaced by the current set.

    A plain copy of a shared hook goes too. Sharing removes it from this
    machine, but a copy already pushed into the database's settings.json
    came back on the next apply beside the projected one, and every push
    was reported twice.
    """
    reached = [hook for hook in hooks if not hook.unsupported(tool)]
    result = _strip(document, lambda entry: not _is_shared(entry))
    for event, rows in list((result.get("hooks") or {}).items()):
        twins = {hook.command for hook in reached if hook.event == event}
        for row in rows if isinstance(rows, list) and twins else []:
            if not isinstance(row, dict) or not isinstance(row.get("hooks"), list):
                continue
            matcher = str(row.get("matcher") or "")
            row["hooks"] = [
                entry for entry in row["hooks"]
                if not (isinstance(entry, dict) and entry.get("command") in twins
                        and any(h.command == entry.get("command") and h.matcher == matcher
                                for h in reached if h.event == event))
            ]
        if isinstance(rows, list):
            result["hooks"][event] = [
                row for row in rows if not (isinstance(row, dict) and row.get("hooks") == [])
            ]
            if not result["hooks"][event]:
                del result["hooks"][event]
    for hook in reached:
        events = result.setdefault("hooks", {})
        if not isinstance(events, dict):
            raise ValueError("hooks 必須是物件")  # noqa: TRY004
        rows = events.setdefault(hook.event, [])
        if not isinstance(rows, list):
            raise ValueError(f"{hook.event} hooks 必須是陣列")  # noqa: TRY004
        rows.append(_row(codex_handler(hook) if tool == "codex" else handler(hook), hook.matcher))
    return result


def project_claude(document: dict) -> dict:
    return _with_hooks(document, load_all(), "claude")


def user_hooks(document: dict) -> list[tuple[str, int, int, dict, dict]]:
    """Claude Code's own command hooks: (event, row index, entry index, row, entry)."""
    found = []
    events = document.get("hooks")
    for event, rows in (events.items() if isinstance(events, dict) else []):
        for row_index, row in enumerate(rows if isinstance(rows, list) else []):
            entries = row.get("hooks") if isinstance(row, dict) else None
            for entry_index, entry in enumerate(entries if isinstance(entries, list) else []):
                if not isinstance(entry, dict) or entry.get("type") != "command":
                    continue
                if str(entry.get("statusMessage", "")).startswith(PREFIX):
                    continue
                found.append((event, row_index, entry_index, row, entry))
    return found


def without_position(document: dict, event: str, row_index: int, entry_index: int) -> dict:
    """The document without that one entry; equal entries elsewhere stay."""
    result = json.loads(json.dumps(document))
    rows = result["hooks"][event]
    entries = rows[row_index]["hooks"]
    del entries[entry_index]
    if not entries:
        del rows[row_index]
    if not rows:
        del result["hooks"][event]
    if not result["hooks"]:
        del result["hooks"]
    return result


def with_plain(document: dict, hook: SharedHook) -> dict:
    """The document with this hook back as Claude Code's own, its projected copy gone."""
    result = _strip(document, lambda entry: not _is_shared(entry, hook.name))
    events = result.setdefault("hooks", {})
    events.setdefault(hook.event, []).append(_row(plain_handler(hook), hook.matcher))
    return result


# ─── Codex ───────────────────────────────────────────────────

def codex_homes() -> list[Path]:
    from .remember_hosts import codex_homes as homes

    return homes()


def codex_document(existing: dict, hooks: list[SharedHook]) -> dict:
    return _with_hooks(existing, hooks, "codex")


def _read_json(path: Path) -> dict:
    memory_paths.assert_plain_path(path, directory=False)
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} 不是 JSON 物件,先手動處理")  # noqa: TRY004
    return data


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    memory_paths._write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _codex_plan(hooks: list[SharedHook], homes: list[Path]) -> list[tuple[Path, dict]]:
    plan = []
    for home in homes:
        path = home / "hooks.json"
        existing = _read_json(path)
        wanted = codex_document(existing, hooks)
        if wanted == existing or (not path.exists() and not wanted.get("hooks")):
            continue
        plan.append((path, wanted))
    return plan


def project_codex(homes: "list[Path] | None" = None) -> list[str]:
    hooks = projected_hooks()
    return _project_codex(hooks, homes if homes is not None else codex_homes())


def _project_codex(hooks: list[SharedHook], homes: list[Path]) -> list[str]:
    plan = _codex_plan(hooks, homes)
    if _windows():
        _write_snapshots(hooks)
    for path, data in plan:
        _write_json(path, data)
    projected = _codex_handlers(hooks)
    written = dict(plan)
    for home in homes:
        path = home / "hooks.json"
        if path.is_file():
            _approve_projection(path, written.get(path), projected, homes)
    return [str(path) for path, _ in plan]


def _approve_projection(path: Path, written: dict | None, projected: dict,
                        homes: list[Path]) -> None:
    from .console import log_warn

    try:
        memory_paths.assert_plain_path(path, directory=False)
        raw = path.read_bytes()
        document = json.loads(raw)
        if not isinstance(document, dict) or (written is not None and document != written):
            raise ValueError("hooks.json 在套用後已變動")
        selected = codex_hook_trust.candidates(path.parent.absolute(), document, projected)
        codex_hook_trust.approve(path, raw, selected, homes)
    except (OSError, RuntimeError, ValueError) as exc:
        log_warn(f"Codex ({path.parent.name}) 無法驗證套用結果:{exc}")


def _codex_handlers(hooks: list[SharedHook]) -> dict:
    return {
        (hook.event, f"{MARKER}{hook.name}"): (hook.matcher or None, codex_handler(hook))
        for hook in hooks if not hook.unsupported("codex")
    }


def preview_codex() -> tuple[list[Path], list[Path]]:
    """List projected files and hooks whose trust is checked on confirmation."""
    homes = codex_homes()
    hooks = projected_hooks()
    planned = dict(_codex_plan(hooks, homes))
    projected = _codex_handlers(hooks)
    changed = list(planned)
    inputs = [definitions_dir()]
    for home in homes:
        path = home / "hooks.json"
        config = home / "config.toml"
        inputs.extend((path, config, home / "herdr-agent-state.sh", home / "herdr-agent-state.ps1"))
        if path in planned or not path.is_file():
            continue
        # Existing trust can name a former declaration at the same key.
        # Preview stays read-only; Codex verifies the hash on confirmation.
        if codex_hook_trust.candidates(home.absolute(), _read_json(path), projected):
            changed.append(path)
    return changed, inputs


def _snake(event: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()


def codex_trusted(home: Path, hook: SharedHook) -> bool:
    """Whether Codex holds a trust record at this hook's own place in that home.

    Codex keys trust by file, event, group and handler, and stores a hash
    of the hook it reviewed. acg cannot recompute that hash, so a record
    means this position was reviewed once, not in its current form.
    """
    path = home / "hooks.json"
    try:
        rows = _read_json(path).get("hooks", {}).get(hook.event, [])
        config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    group = next((index for index, row in enumerate(rows if isinstance(rows, list) else [])
                  if isinstance(row, dict)
                  and any(_is_shared(entry, hook.name) for entry in row.get("hooks", []))), None)
    if group is None:
        return False
    state = config.get("hooks", {}).get("state", {})
    record = state.get(f"{path}:{_snake(hook.event)}:{group}:0") if isinstance(state, dict) else None
    return isinstance(record, dict) and bool(record.get("trusted_hash"))


# ─── Antigravity ─────────────────────────────────────────────

def agy_hooks_path() -> Path:
    from .remember_hosts import AGY_HOOKS

    return AGY_HOOKS


def _acg_command(*args: str, windows: bool = False) -> str:
    from .paths import scheduled_command

    # Antigravity 用 sh -c 跑;正斜線在每個平台的 shell 都認得
    words = [part.replace("\\", "/") for part in scheduled_command()] + list(args)
    if windows:
        # Codex 在 Windows 交給 cmd/PowerShell,單引號在那裡不是引號
        return subprocess.list2cmdline(words)
    return " ".join(shlex.quote(word) for word in words)


def _owned(value: object) -> bool:
    """An Antigravity entry acg wrote: it calls the adapter. Other acg- keys are not ours."""
    return _ADAPTER in json.dumps(value)


def agy_document(existing: dict, hooks: list[SharedHook]) -> dict:
    result = {
        key: value for key, value in existing.items()
        if not (key.startswith(AGY_PREFIX) and _owned(value))
    }
    reached = [hook for hook in hooks if not hook.unsupported("agy")]
    for hook in reached:
        call = {
            "type": "command", "command": _acg_command(_ADAPTER, hook.name, _digest(hook)),
            # 轉接要先啟動 acg 才輪到腳本;Windows 上光啟動就要一兩秒
            "timeout": hook.timeout + _AGY_ADAPTER_SECONDS,
        }
        if hook.event in AGY_TOOL_EVENTS:
            handlers: list = [{"matcher": hook.agy_matcher(), "hooks": [call]}]
        else:
            handlers = [call]
        event = AGY_EVENT_NAMES.get(hook.event, hook.event)
        result[f"{AGY_PREFIX}{hook.name}"] = {"enabled": True, event: handlers}
    # 提示 hook 自己注入;只有把內容留到下一步的 hook 才需要 acg-inject
    if any(hook.event not in AGY_EVENT_NAMES for hook in reached):
        result[AGY_INJECT] = {"enabled": True, "PreInvocation": [{
            "type": "command", "command": _inject_command(), "timeout": 10,
        }]}
    return result


def _inject_command() -> str:
    """acg-inject runs before every model step, so it starts acg only when something waits.

    Starting acg costs a few hundred milliseconds, and most steps have
    nothing to hand over. The folder is worked out when the hook runs, the
    way _context_dir() does, not fixed at apply: apply's environment need
    not be Antigravity's. Windows keeps the plain call; which shell
    Antigravity uses there has not been checked.
    """
    call = _acg_command(_ADAPTER, "--inject")
    if _windows():
        return call
    # 沒事時也要讀完 stdin:提早結束的話,Antigravity 寫 payload 可能碰到斷掉的管線
    gate = (
        'd="${XDG_STATE_HOME:-$HOME/.local/state}/acg/agy-hook-context"; '
        f'for f in "$d"/*.txt; do [ -e "$f" ] && exec {call}; done; '
        "cat >/dev/null; echo '{}'"
    )
    # 包在 sh -c 裡:Antigravity 交給 shell 跑還是自己切參數直接執行,兩種都成立
    return f"sh -c {shlex.quote(gate)}"


def _snapshot_dir() -> Path:
    from .autoupdate import state_dir

    return state_dir() / "agy-hooks"


def _snapshots(hooks: list[SharedHook]) -> dict[Path, dict]:
    """What the adapter runs: fixed at apply, like the copies Claude Code and Codex get.

    Reading the data repository at run time would let a changed
    definition run in Antigravity before anyone applied it.
    """
    return {
        _snapshot_dir() / f"{hook.name}.json": _snapshot(hook)
        for hook in hooks
        if not hook.unsupported("agy") or (_windows() and not hook.unsupported("codex"))
    }


def _snapshot(hook: SharedHook) -> dict:
    return {"event": hook.event, "command": hook.command, "timeout": hook.timeout}


def _digest(hook_or_snapshot: "SharedHook | dict") -> str:
    """Pins a tool's hook entry to the snapshot it was applied with.

    Codex and Antigravity share one snapshot per hook; applying one tool
    rewrites what the other's entry would run. The adapter refuses a
    snapshot whose digest is not the one its entry carries.
    """
    data = _snapshot(hook_or_snapshot) if isinstance(hook_or_snapshot, SharedHook) else hook_or_snapshot
    text = json.dumps(data, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _write_snapshots(hooks: list[SharedHook]) -> None:
    snapshots = _snapshots(hooks)
    root = _snapshot_dir()
    stale = [path for path in root.glob("*.json") if path not in snapshots] if root.is_dir() else []
    for path, data in snapshots.items():
        if not path.is_file() or _read_json(path) != data:
            _write_json(path, data)
    for path in stale:
        path.unlink()


def project_agy() -> list[str]:
    from .remember_hosts import _load_agy_hooks, _write_agy_hooks

    hooks = projected_hooks()
    existing = _load_agy_hooks()
    wanted = agy_document(existing, hooks)
    _write_snapshots(hooks)
    if wanted == existing:
        return []
    _write_agy_hooks(wanted)
    return [str(agy_hooks_path())]


def project_tools(tools: list[str]) -> list[str]:
    """Codex and Antigravity keep hooks outside what apply mirrors; Claude's ride in settings.json.

    Every Codex home is read and checked before the first write, so one
    that cannot be read stops the projection instead of leaving it half done.
    """
    hooks = projected_hooks()
    changed = _project_codex(hooks, codex_homes()) if "codex" in tools else []
    if "agy" in tools:
        changed += project_agy()
    return changed


def with_followers(tools: list[str]) -> list[str]:
    """`tools`, plus Codex or Antigravity when applying Claude would leave their shared hooks behind.

    A shared hook runs a script from Claude's skills. Applying Claude alone
    moved a renamed skill, and Codex kept calling the old path (exit 127,
    2026-12-21). Only a tool that already has shared hooks follows.
    """
    if "claude" not in tools:
        return tools
    followers = []
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        if "codex" not in tools and any(
            _is_shared(entry) for home in codex_homes() for entry in _entries(_read_json(home / "hooks.json"))
        ):
            followers.append("codex")
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        from .remember_hosts import _load_agy_hooks

        if "agy" not in tools and any(
            key.startswith(AGY_PREFIX) and _owned(value) for key, value in _load_agy_hooks().items()
        ):
            followers.append("agy")
    return [*tools, *followers]


def _entries(document: dict) -> Iterator[dict]:
    events = document.get("hooks")
    for rows in events.values() if isinstance(events, dict) else []:
        for row in rows if isinstance(rows, list) else []:
            for entry in (row.get("hooks") or []) if isinstance(row, dict) else []:
                if isinstance(entry, dict):
                    yield entry


_WORD = re.compile(r"""\"([^\"]+)\"|'([^']+)'|(\S+)""")
_SCRIPT = (".sh", ".py", ".js", ".mjs", ".cjs", ".ps1", ".cmd", ".bat")


def _missing_script(command: object) -> str:
    """The script this hook command runs, when it is a plain path that is not there."""
    for match in _WORD.finditer(command) if isinstance(command, str) else []:
        word = next(part for part in match.groups() if part)
        # 共用 hook 的指令寫 "$HOME/…";認不得的變數留著 $,就不是絕對路徑,不判斷
        path = Path(os.path.expandvars(os.path.expanduser(word)))
        if word.lower().endswith(_SCRIPT) and path.is_absolute() and not path.exists():
            return word
    return ""


def broken_hooks() -> list[tuple[str, str]]:
    """(tool, script) for each hook that points at a script that is gone: it fails without a word."""
    from .remember_hosts import _load_agy_hooks

    found: dict[tuple[str, str], None] = {}

    def look(tool: str, commands: "Iterable[object]") -> None:
        for command in commands:
            if script := _missing_script(command):
                found[(tool, script)] = None

    def commands_in(value: object) -> "Iterator[object]":
        if isinstance(value, dict):
            yield value.get("command")
            for inner in value.values():
                yield from commands_in(inner)
        elif isinstance(value, list):
            for inner in value:
                yield from commands_in(inner)

    for home in codex_homes():
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            look(f"Codex ({home.name})", (entry.get("command") for entry in _entries(_read_json(home / "hooks.json"))))
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        document = _load_agy_hooks()
        look("Antigravity", commands_in({
            key: value for key, value in document.items()
            if not (isinstance(value, dict) and value.get("enabled") is False)
        }))
        if any(key.startswith(AGY_PREFIX) and _owned(value) for key, value in document.items()):
            look("Antigravity", (_read_json(path).get("command") for path in _snapshot_dir().glob("*.json")))
    return list(found)


def pending_projection(tool: str) -> list[Path]:
    """What project_tools would write for this tool, without writing it.

    Status compares the repository with live files, and these live
    outside what apply mirrors; a newer acg that writes them differently
    from the same commit would otherwise look already applied.
    """
    hooks = projected_hooks()
    pending: list[Path] = []
    if tool == "codex":
        pending += [path for path, _ in _codex_plan(hooks, codex_homes())]
    if tool == "agy":
        from .remember_hosts import _load_agy_hooks

        existing = _load_agy_hooks()
        if agy_document(existing, hooks) != existing:
            pending.append(agy_hooks_path())
    if tool == "agy" or (tool == "codex" and _windows()):
        pending += _stale_snapshots(hooks)
    return pending


def _stale_snapshots(hooks: list[SharedHook]) -> list[Path]:
    snapshots = _snapshots(hooks)
    root = _snapshot_dir()
    stale = [path for path in root.glob("*.json") if path not in snapshots] if root.is_dir() else []
    changed = [path for path, data in snapshots.items() if not path.is_file() or _read_json(path) != data]
    return sorted(changed + stale)


# ─── the Antigravity adapter (`__agy-hook`) ──────────────────

def _context_dir() -> Path:
    from .autoupdate import state_dir

    return state_dir() / "agy-hook-context"


def _context_file(conversation: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", conversation)[:80] or "unknown"
    return _context_dir() / f"{safe}.txt"


def claude_payload(agy: dict, event: str) -> dict:
    """Antigravity's payload in Claude Code's shape, so one script serves every tool."""
    call = agy.get("toolCall")
    if not isinstance(call, dict):
        call = {}
    args = call.get("args")
    if not isinstance(args, dict):
        args = {}
    paths = agy.get("workspacePaths")
    if not isinstance(paths, list):
        paths = []
    tool = str(call.get("name", ""))
    names = {value: key for key, value in AGY_TOOLS.items()}
    payload: dict = {
        "hook_event_name": event,
        "session_id": str(agy.get("conversationId", "")),
        "cwd": str(args.get("Cwd") or (paths[0] if paths else "")),
        "transcript_path": str(agy.get("transcriptPath", "")),
    }
    if tool:
        payload["tool_name"] = names.get(tool, tool)
        payload["tool_input"] = (
            {"command": str(args.get("CommandLine", ""))} if tool == "run_command" else args
        )
    if event == "UserPromptSubmit":
        payload["prompt"] = str(agy.get("lastUserInput", ""))
    return payload


def _additional_context(output: str) -> str:
    try:
        data = json.loads(output)
    except ValueError:
        return ""
    specific = data.get("hookSpecificOutput") if isinstance(data, dict) else None
    text = specific.get("additionalContext") if isinstance(specific, dict) else None
    return text.strip() if isinstance(text, str) else ""


def _bash() -> "str | None":
    """Git Bash on Windows, where `bash` on PATH may be WSL's launcher instead."""
    import shutil

    found = shutil.which("bash")
    if os.name == "nt":
        git = shutil.which("git")
        folder = Path(git).resolve().parent if git else None
        for _ in range(3):
            if folder is None:
                break
            candidate = folder / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
            folder = folder.parent if folder.parent != folder else None
        if found and _wsl_launcher(found):
            return None
    return found


def _wsl_launcher(path: str) -> bool:
    """System32's bash.exe and the WindowsApps alias start WSL, not a Windows bash."""
    parts = {part.lower() for part in PureWindowsPath(path).parts}
    return "system32" in parts or "windowsapps" in parts


def _shell(command: str) -> list[str]:
    bash = _bash()
    if bash and _windows() and command.split(None, 1)[:1] == ["bash"]:
        # 指令裡的 bash 在 Git Bash 裡也可能找到 WSL 的那個;換成找到的 Git Bash 本身
        command = shlex.quote(bash.replace("\\", "/")) + command[len("bash"):]
    return [bash, "-c", command] if bash else ["sh", "-c", command]


def _log_failure(name: str, done: "subprocess.CompletedProcess[str]") -> None:
    if done.returncode == 0:
        return
    tail = " | ".join((done.stderr or "").strip().splitlines()[-5:])
    _log(name, f"exit {done.returncode}: {tail}")


def _log(name: str, message: str) -> None:
    """A hook that fails must leave a trace: the tools show nothing on Windows."""
    from datetime import datetime

    from .autoupdate import state_dir

    line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {name} {message}\n"
    path = state_dir() / "hook-errors.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def _load_snapshot(args: list[str]) -> "tuple[str, dict] | None":
    """The snapshot an entry names, if it is still the one that entry was applied with.

    An entry written before entries carried a digest has none; it runs
    whatever snapshot is there, as it always did.
    """
    name = args[0] if args else ""
    if not valid_name(name):
        _log(name or "-", "invalid hook name")
        return None
    snapshot = _read_json(_snapshot_dir() / f"{name}.json")
    if not isinstance(snapshot.get("command"), str) or not isinstance(snapshot.get("event"), str):
        _log(name, "no snapshot; run acg apply")
        return None
    if len(args) > 1 and args[1] != _digest(snapshot):
        _log(name, "snapshot changed since this tool was applied; run acg apply")
        return None
    return name, snapshot


def _run_snapshot(
    name: str, snapshot: dict, stdin: str, cwd: "str | None",
) -> "subprocess.CompletedProcess[str] | None":
    timeout = snapshot.get("timeout") if isinstance(snapshot.get("timeout"), int) else 60
    try:
        done = subprocess.run(
            _shell(snapshot["command"]), input=stdin, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False, cwd=cwd or None,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if _windows() else 0,
        )
    except subprocess.TimeoutExpired:
        _log(name, f"timed out after {timeout}s")
        return None
    except OSError as error:
        _log(name, f"could not start: {error}")
        return None
    _log_failure(name, done)
    return done


def _payload_cwd(raw: str) -> "str | None":
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return None
    cwd = payload.get("cwd") if isinstance(payload, dict) else None
    return cwd if isinstance(cwd, str) else None


def _passthrough(args: list[str], raw: str) -> int:
    """Codex on Windows calls this: the hook's own stdin, stdout and exit code."""
    try:
        loaded = _load_snapshot(args)
        if loaded is None:
            return 1
        done = _run_snapshot(*loaded, raw, _payload_cwd(raw))
    except Exception as error:  # noqa: BLE001 — 轉接器壞掉不能卡住 Codex 的回合
        _log(args[0] if args else "-", f"adapter error: {error!r}")
        return 1
    if done is None:
        return 1
    sys.stdout.write(done.stdout)
    return done.returncode


def run_agy_hook(args: list[str]) -> int:
    """Antigravity calls this; it must answer JSON and never fail the turn."""
    if args[:1] == ["--run"]:
        return _passthrough(args[1:3], sys.stdin.read())
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        reply = _inject(payload) if args[:1] == ["--inject"] else _relay(args[:2], payload)
    except Exception as error:  # noqa: BLE001 — hook 壞掉不能卡住 Antigravity 的對話
        # 吞掉不留紀錄的話,Windows 上整個 hook 安靜地沒作用,只能靠猜
        _log(args[0] if args else "-", f"adapter error: {error!r}")
        reply = {}
    print(json.dumps(reply, ensure_ascii=False))
    return 0


_PROMPT_HASH = re.compile(r"[0-9a-f]{64}")


def _prompt_memo(name: str) -> Path:
    return _snapshot_dir() / "prompt-memo" / f"{name}.json"


def _prompt_reply(name: str, snapshot: dict, payload: dict) -> dict:
    """Run a prompt hook once per message and inject its answer at every step.

    A hook may have side effects, and one that draws something at random
    would otherwise change its answer mid-reply. Only the latest message is
    kept, so a machine's many conversations leave no pile of files; two at
    once just run the hook again.
    """
    converted = claude_payload(payload, snapshot["event"])
    # 只存雜湊:提示原文可能是使用者貼上的密碼或授權碼,不能明文落地
    # surrogatepass:用 replace 的話,孤立的 surrogate 和 "?" 會算出同一個雜湊
    prompt = hashlib.sha256(
        str(converted["prompt"]).encode("utf-8", "surrogatepass")
    ).hexdigest()
    key = {"conversation": converted["session_id"], "prompt": prompt,
           "digest": _digest(snapshot)}
    memo = _prompt_memo(name)
    known = _read_json(memo) if memo.is_file() else {}
    if known and not _PROMPT_HASH.fullmatch(str(known.get("prompt", ""))):
        # 1.0.157 之前的 memo 存的是提示原文;寫新的那步可能失敗,所以先刪
        try:
            memo.unlink()
        except OSError as error:
            _log(name, f"could not remove an old prompt memo: {error!r}")
        known = {}
    # 第一步一定重跑:同一句話再送一次是另一則訊息
    if payload.get("invocationNum") and {k: known.get(k) for k in key} == key:
        text = str(known.get("text", ""))
    else:
        done = _run_snapshot(
            name, snapshot, json.dumps(converted, ensure_ascii=False), converted["cwd"],
        )
        if done is None:
            return {}
        text = _additional_context(done.stdout)
        if done.stdout.strip() and not text:
            _log(name, "prompt hook printed no additionalContext")
        try:
            memo.parent.mkdir(parents=True, exist_ok=True)
            _write_json(memo, {**key, "text": text})
        except (OSError, RuntimeError, ValueError) as error:
            # 記不住只代表下一步會重跑一次 hook;這一步的注入不能因此丟掉
            _log(name, f"could not record the prompt memo: {error!r}")
    # 這個事件本身就能注入。留給 acg-inject 的話,兩者誰先跑不一定,
    # 而回覆前的最後一步一過,留著的內容就送不到這一則了
    return {"injectSteps": [{"ephemeralMessage": text}]} if text else {}


def _relay(args: list[str], payload: dict) -> dict:
    loaded = _load_snapshot(args)
    if loaded is None:
        return {}
    name, snapshot = loaded
    # Sidebar metadata can change between steps. Only cache prompt text for injection.
    if snapshot["event"] in AGY_EVENT_NAMES and not is_sidebar(name):
        return _prompt_reply(name, snapshot, payload)
    converted = claude_payload(payload, snapshot["event"])
    # 跑的是 apply 當時定案的指令,跟 Claude Code、Codex 拿到的那份一樣
    done = _run_snapshot(name, snapshot, json.dumps(converted, ensure_ascii=False), converted["cwd"])
    if done is None:
        return {}
    text = _additional_context(done.stdout)
    if text and converted["session_id"]:
        path = _context_file(converted["session_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    return {}


# acg-inject 的閘門看不出是哪段對話的提醒:對話在下一步之前就結束,留下的檔案會讓
# 每段對話的每一步都啟動 acg。正常情況下一步就會接走,放一小時還在就是沒人要了
_CONTEXT_MAX_AGE = 3600


def _prune_context(keep: "Path | None") -> None:
    import time

    root = _context_dir()
    now = time.time()
    for path in root.glob("*.txt") if root.is_dir() else []:
        try:
            if path != keep and now - path.lstat().st_mtime > _CONTEXT_MAX_AGE:
                path.unlink()
        except OSError:
            pass


def _inject(payload: dict) -> dict:
    conversation = str(payload.get("conversationId", ""))
    _prune_context(_context_file(conversation) if conversation else None)
    if not conversation:
        return {}
    path = _context_file(conversation)
    # 先搬開再讀:搬開之後才追加的提醒進新檔留給下一步;兩個同時搬只有一個成功
    taken = path.with_name(f"{path.stem}.{os.getpid()}.taking")
    try:
        os.replace(path, taken)
    except OSError:
        return {}
    try:
        text = taken.read_text(encoding="utf-8").strip()
    finally:
        taken.unlink(missing_ok=True)
    return {"injectSteps": [{"ephemeralMessage": text}]} if text else {}
