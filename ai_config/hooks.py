"""Machine-local Claude Code hooks: one registry, one strip, one install.

A hook's command is an absolute path to this machine's own interpreter, so
it can never travel. But settings.json is a file acg synchronises, so every
hook installed there has to be stripped on the way into the database and
restored on the way out — otherwise one machine's paths reach every other,
which is exactly how a hand-written commit check ended up pointed at
/usr/bin/python3 on a Windows box.

Three features learned that separately, each with its own copy of the strip
and preserve pass, and tools/claude.py chained them one call deep per
feature. A fourth would have meant a fourth layer. They are entries in the
table below instead: acg owns the mechanism, a feature owns only what its
hook does.
"""

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field

from . import memory_paths, versions
from .paths import CLAUDE_HOME, scheduled_command

PREFIX = "acg："


@dataclass(frozen=True)
class Hook:
    """One machine-local hook: what to call, on which events."""

    name: str
    marker: str
    events: tuple[str, ...]
    command: str
    summary: str
    timeout: int = 10
    matcher: str = ""
    # Some hooks take a fixed argument after the command name.
    extra_args: tuple[str, ...] = field(default_factory=tuple)
    # 有些參數要在安裝當下才算得出來(例如這台的資料庫路徑)
    dynamic_args: "Callable[[], tuple[str, ...]] | None" = None
    # 每次呼叫工具都會跑的,先問 acg-hook(hook/):確定沒事就不必啟動 Python
    gated: bool = False


REGISTRY: dict[str, Hook] = {}


def register(hook: Hook) -> Hook:
    REGISTRY[hook.name] = hook
    return hook


MEMORY_ENTRY = register(Hook(
    name="memory-entry",
    marker=f"{PREFIX}檢查專案日誌入口",
    events=("SessionStart", "UserPromptSubmit"),
    command="__memory-project-entry",
    summary="開會話時修復專案日誌入口(記憶啟用時自動裝)",
    # 入口只認這台的資料庫路徑;少了它 hook 會安靜地什麼都不做
    dynamic_args=lambda: (str(memory_paths.SCRIPT_DIR),),
))

HANDOFF_REMINDER = register(Hook(
    name="handoff-reminder",
    marker=f"{PREFIX}交接用量提醒",
    events=("UserPromptSubmit", "PostToolUse", "Stop", "PreCompact", "SessionEnd"),
    command="__handoff-reminder",
    timeout=15,
    gated=True,
    summary="context 用量到門檻時提醒整理交接,快滿時一定要寫好(需 statusLine,由 handoff remind 管)",
))

COMMIT_STYLE = register(Hook(
    name="commit-style",
    marker=f"{PREFIX}commit 訊息風格",
    events=("PreToolUse",),
    command="__commit-style",
    matcher="Bash",
    gated=True,
    summary="git commit 主旨不符 type(scope): description 就擋下並說明",
))

COMMAND_GUARD = register(Hook(
    name="command-guard",
    marker=f"{PREFIX}指令禁用規則",
    events=("PreToolUse",),
    command="__command-guard",
    # Agent(舊版 Task):審查這類子代理要指定的 model 也由同一份規則檔檢查
    matcher="Bash|Agent|Task",
    timeout=10,
    gated=True,
    summary="Bash 指令或子代理違反資料庫 claude/command-guard.json 的規則就擋下並說明",
    # 規則放在資料庫裡跟著同步;hook 只認這台的資料庫路徑
    dynamic_args=lambda: (str(memory_paths.SCRIPT_DIR),),
))


# 別的工具在每台各自裝、指向本機腳本的 hook:跟 acg 自己的一樣不進資料庫,
# 套用時留在這台。herdr integration install claude 寫的那支是絕對路徑,
# 同步出去,沒裝 herdr 的機器(Windows 也是)每開一個 session 就報錯一次
_FOREIGN_LOCAL_SCRIPTS = ("herdr-agent-state.sh", "herdr-agent-state.ps1")


def _foreign_local(hook: dict) -> bool:
    parts = [hook.get("command"), *(hook.get("args") or [])]
    return any(
        isinstance(part, str) and script in part
        for part in parts for script in _FOREIGN_LOCAL_SCRIPTS
    )


def _owned_by_any(hook: object) -> bool:
    if not isinstance(hook, dict):
        return False
    message = hook.get("statusMessage")
    return (isinstance(message, str) and message.startswith(PREFIX)) or _foreign_local(hook)


def _owned_by(hook: object, marker: str) -> bool:
    return isinstance(hook, dict) and hook.get("statusMessage") == marker


def _strip(document: dict, keep: Callable[[object], bool]) -> dict:
    """Remove every hook entry `keep` rejects, leaving other tools' alone."""
    result = copy.deepcopy(document)
    events = result.get("hooks")
    if not isinstance(events, dict):
        return result
    for event in list(events):
        rows = events.get(event)
        if not isinstance(rows, list):
            continue
        kept = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("hooks"), list):
                kept.append(row)
                continue
            hooks = [h for h in row["hooks"] if keep(h)]
            if hooks == row["hooks"]:
                kept.append(row)
            elif hooks:
                kept.append({**row, "hooks": hooks})
        if kept:
            events[event] = kept
        else:
            events.pop(event, None)
    if not events and result.get("hooks") != document.get("hooks"):
        result.pop("hooks", None)
    return result


def without_hooks(document: dict) -> dict:
    """Every acg-owned hook removed — what the database is allowed to see."""
    return _strip(document, lambda hook: not _owned_by_any(hook))


def preserve_hooks(source: dict, target: dict) -> dict:
    """Carry this machine's own hooks across an incoming settings document."""
    result = without_hooks(source)
    events = target.get("hooks", {})
    if not isinstance(events, dict):
        return result
    for event, rows in events.items():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("hooks"), list):
                continue
            owned = [h for h in row["hooks"] if _owned_by_any(h)]
            if owned:
                result.setdefault("hooks", {}).setdefault(event, []).append(
                    {**row, "hooks": copy.deepcopy(owned)}
                )
    return result


def owned_by(hook: object, marker: str) -> bool:
    return _owned_by(hook, marker)


def without_one(document: dict, hook: Hook) -> dict:
    """Remove just this hook's entries — for a feature that manages its own."""
    return _strip(document, lambda h: not _owned_by(h, hook.marker))


def preserve_one(source: dict, target: dict, hook: Hook) -> dict:
    result = without_one(source, hook)
    events = target.get("hooks", {})
    if not isinstance(events, dict):
        return result
    for event in hook.events:
        rows = events.get(event, [])
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("hooks"), list):
                continue
            owned = [h for h in row["hooks"] if _owned_by(h, hook.marker)]
            if owned:
                result.setdefault("hooks", {}).setdefault(event, []).append(
                    {**row, "hooks": copy.deepcopy(owned)}
                )
    return result


def settings_path():
    return CLAUDE_HOME / "settings.json"


def read_settings() -> dict:
    path = settings_path()
    memory_paths.assert_plain_path(path, directory=False)
    if not path.exists():
        return {}
    document = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(document, dict):
        raise ValueError("Claude settings.json 必須是物件")  # noqa: TRY004
    return document


def write_settings(document: dict) -> None:
    """Replace Claude Code's settings.json, under the same lock apply takes."""
    from .locking import apply_lock

    with apply_lock():
        memory_paths._write_text_atomic(
            settings_path(), json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        )


def hook_entry(hook: Hook) -> dict:
    # sys.executable 可能是 versions/<版號>/ 裡的實體檔;那個目錄會被清掉,
    # hook 就指向不存在的檔案。固定入口每次更新都會換成新版。
    argv = scheduled_command()
    if hook.gated and argv == [str(versions.stable_path())]:
        argv = [versions.hook_gate() or argv[0]]
    entry = {
        "type": "command", "command": argv[0],
        "args": [
            *argv[1:], hook.command, *hook.extra_args,
            *(hook.dynamic_args() if hook.dynamic_args else ()),
        ],
        "statusMessage": hook.marker, "timeout": hook.timeout,
    }
    row = {"hooks": [entry]}
    return {"matcher": hook.matcher, **row} if hook.matcher else row


def installed(document: dict, hook: Hook) -> bool:
    for event in hook.events:
        rows = document.get("hooks", {}).get(event)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("hooks"), list) and any(
                _owned_by(h, hook.marker) for h in row["hooks"]
            ):
                return True
    return False


def current(document: dict, hook: Hook) -> bool:
    """Installed exactly as hook_entry() would write it, once per event.

    Reinstalling strips and appends, which moves the row behind whatever
    another feature added since; without this check a second install
    rewrites settings.json only to change the order.
    """
    wanted = hook_entry(hook)
    events = document.get("hooks")
    if not isinstance(events, dict):
        return False
    for event in hook.events:
        rows = events.get(event)
        if not isinstance(rows, list):
            return False
        owned = [
            row for row in rows
            if isinstance(row, dict) and isinstance(row.get("hooks"), list)
            and any(_owned_by(h, hook.marker) for h in row["hooks"])
        ]
        if owned != [wanted]:
            return False
    return True


def configure(hook: Hook, enabled: bool) -> bool:
    """Install or remove one hook here; returns whether it ends up installed."""
    from .locking import apply_lock

    with apply_lock():
        document = read_settings()
        if enabled and current(document, hook):
            return True
        result = _strip(document, lambda h: not _owned_by(h, hook.marker))
        if enabled:
            events = result.setdefault("hooks", {})
            if not isinstance(events, dict):
                raise ValueError("Claude hooks 必須是物件")
            for event in hook.events:
                rows = events.setdefault(event, [])
                if not isinstance(rows, list):
                    raise ValueError(f"Claude {event} hooks 必須是陣列")  # noqa: TRY004
                rows.append(copy.deepcopy(hook_entry(hook)))
        if result != document:
            memory_paths._write_text_atomic(
                settings_path(),
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            )
        return installed(result, hook)


def refresh() -> list[str]:
    """Point installed hooks at the current launcher; returns what changed.

    A hook written by an older release can name a version directory that
    has since been pruned, and Claude Code then fails every prompt with
    ENOENT. Only hooks already installed are touched.
    """
    return list(refresh_detail())


def refresh_detail() -> dict[str, set[str]]:
    """refresh(), also saying which part of each hook was out of date.

    The parts are "command" and "args". A release that dropped an argument
    and one that moved the launcher are both repaired here, and telling
    the user the launcher moved when only an argument came back misleads.
    """
    document = read_settings()
    stale: dict[str, set[str]] = {}
    for hook in REGISTRY.values():
        if not installed(document, hook):
            continue
        wanted = hook_entry(hook)["hooks"][0]
        for event in hook.events:
            for row in document.get("hooks", {}).get(event, []):
                for entry in row.get("hooks", []) if isinstance(row, dict) else []:
                    if not _owned_by(entry, hook.marker):
                        continue
                    parts = {
                        part for part in ("command", "args")
                        if entry.get(part) != wanted[part]
                    }
                    # 新版改了 matcher(例如多檢查一種工具)時，舊的那列要跟著換
                    if hook.matcher and row.get("matcher") != hook.matcher:
                        parts.add("matcher")
                    if parts:
                        stale.setdefault(hook.name, set()).update(parts)
    for name in stale:
        configure(REGISTRY[name], True)
    return stale


_REFRESH_MESSAGES = {
    frozenset({"command"}): "已把 hook 改指向目前的執行檔",
    frozenset({"args"}): "已補回 hook 的參數",
    frozenset({"command", "args"}): "已更新 hook 的執行檔與參數",
}
_REFRESH_PARTS = {"command": "執行檔", "args": "參數", "matcher": "適用的工具"}


def _refresh_credential_binding() -> None:
    """The data repository's credential helper names an executable too.

    Bound from a versions/<version>/ path, it broke once that directory
    was pruned, and push failed before anything repaired it.
    """
    from . import paths
    from .console import log_info
    from .ghauth_binding import refresh_binding

    try:
        changed = refresh_binding(paths.SCRIPT_DIR)
    except Exception:  # noqa: BLE001 — 順手的修正不能讓 apply/update 失敗
        return
    if changed:
        log_info("已把資料庫的 credential helper 改指向目前的執行檔")


def refresh_all() -> None:
    """Best-effort repair after apply/update; a broken settings.json is reported elsewhere."""
    from . import handoff_reminder
    from .console import log_info, log_warn

    # 跟 hook 無關,前面失敗也要照做:舊版 codex 函式靠這裡拿掉
    _refresh_shell_block()
    _refresh_agy_accounts()
    from .remember_hosts import refresh_agy

    try:
        for line in refresh_agy():
            log_info(line)
    except (OSError, RuntimeError, ValueError) as exc:
        log_warn(f"Antigravity 的 Remember hook 沒有更新:{exc}")
    try:
        changed = refresh_detail()
        handoff_reminder.refresh()
    except Exception as exc:  # noqa: BLE001 — 順手的修正不能讓 apply/update 失敗
        log_warn(f"hook 路徑沒有更新:{exc}")
        return
    _refresh_credential_binding()
    grouped: dict[frozenset, list[str]] = {}
    for name, parts in changed.items():
        grouped.setdefault(frozenset(parts), []).append(name)
    for parts, names in grouped.items():
        message = _REFRESH_MESSAGES.get(parts) or "已更新 hook 的" + "與".join(
            _REFRESH_PARTS[part] for part in _REFRESH_PARTS if part in parts
        )
        log_info(f"{message}:{', '.join(names)}")


def _refresh_shell_block() -> None:
    from . import messaging
    from .console import log_info, log_warn

    try:
        changed, failed = messaging.refresh_shell_block()
    except Exception as exc:  # noqa: BLE001 — 順手的修正不能讓 apply/update 失敗
        log_warn(f"acg msg 區塊沒有更新:{exc}")
        return
    for path in changed:
        log_info(f"已更新 {path} 裡的 acg msg 區塊;開新的終端機後生效")
    for path, reason in failed:
        log_warn(f"{path} 裡的 acg msg 區塊沒有更新({reason});舊的 codex 函式可能還在,請手動刪掉")


def _refresh_agy_accounts() -> None:
    from . import agy_accounts
    from .console import log_info, log_warn

    try:
        for note in agy_accounts.refresh():
            log_info(note)
    except Exception as exc:  # noqa: BLE001 — 順手的修正不能讓 apply/update 失敗
        log_warn(f"Antigravity 帳號的設定沒有更新:{exc}")


def states() -> list[tuple[Hook, bool]]:
    document = read_settings()
    return [(hook, installed(document, hook)) for hook in REGISTRY.values()]
