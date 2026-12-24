"""Claude context reminders; settings and usage remain machine-local."""

import base64
import copy
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypeGuard

from . import config, memory_paths
from .locking import apply_lock
from .paths import NATIVE_WINDOWS, scheduled_command

STATUS_COMMAND = "__handoff-statusline"
HOOK_COMMAND = "__handoff-reminder"
MARKER = "acg：交接用量提醒"
EVENTS = ("UserPromptSubmit", "PostToolUse", "Stop", "PreCompact", "SessionEnd")
DEFAULT_THRESHOLD = 70
# 用到這個百分比就一定要寫好交接;存在本機 config.json,0 是關閉
FORCE_KEY = "memory_handoff_force_percent"
DEFAULT_FORCE = 90
# 還沒寫交接時最多擋幾次:寫不成(沒權限、指令壞了)也不能讓對話停不下來
MAX_ASKS = 2
MAX_AGE = 300
MAX_INPUT = 4 * 1024 * 1024
_WRAPPER = re.compile(
    r"(?:^| )__handoff-statusline ([A-Za-z0-9_=-]+) ([0-9]+)$"
)


def _threshold(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 99:
        raise ValueError("提醒門檻必須是 1 到 99 的整數百分比")
    return value


def _decode(value: str) -> dict | None:
    original = json.loads(base64.urlsafe_b64decode(value).decode("utf-8"))
    if original is not None and (
        not isinstance(original, dict)
        or original.get("type") != "command"
        or not isinstance(original.get("command"), str)
    ):
        raise ValueError("無法辨識原本的 status line")
    return original


def _wrapper(document: dict) -> tuple[dict | None, int] | None:
    line = document.get("statusLine")
    if not isinstance(line, dict) or not isinstance(line.get("command"), str):
        return None
    match = _WRAPPER.search(line["command"])
    if match is None:
        return None
    return _decode(match[1]), _threshold(int(match[2]))


def _owned(hook: object) -> bool:
    return isinstance(hook, dict) and hook.get("statusMessage") == MARKER


def without_settings(document: dict) -> dict:
    """Recover the portable status line and remove only our hook entries."""
    result = copy.deepcopy(document)
    wrapped = _wrapper(result)
    if wrapped is not None:
        if wrapped[0] is None:
            result.pop("statusLine", None)
        else:
            result["statusLine"] = wrapped[0]
    events = result.get("hooks", {})
    if not isinstance(events, dict):
        return result
    for event in EVENTS:
        rows = events.get(event)
        if not isinstance(rows, list):
            continue
        kept = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("hooks"), list):
                kept.append(row)
                continue
            hooks = [hook for hook in row["hooks"] if not _owned(hook)]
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


def _encode(original: dict | None) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(original, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")


def preserve_settings(source: dict, target: dict) -> dict:
    """Keep this machine's executable while applying the new shared display."""
    result = without_settings(source)
    wrapped = _wrapper(target)
    if wrapped is not None:
        line = copy.deepcopy(target["statusLine"])
        match = _WRAPPER.search(line["command"])
        assert match is not None  # _wrapper 已經比對成功
        line["command"] = (
            line["command"][:match.start(1)]
            + _encode(result.get("statusLine"))
            + f" {wrapped[1]}"
        )
        original = result.get("statusLine") or {}
        result["statusLine"] = {**original, "type": "command", "command": line["command"]}
    events = target.get("hooks", {})
    if not isinstance(events, dict):
        return result
    for event in EVENTS:
        rows = events.get(event, [])
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("hooks"), list):
                continue
            owned = [hook for hook in row["hooks"] if _owned(hook)]
            if owned:
                result.setdefault("hooks", {}).setdefault(event, []).append(
                    {**row, "hooks": copy.deepcopy(owned)}
                )
    return result


def _settings() -> dict:
    path = memory_paths.CLAUDE_HOME / "settings.json"
    memory_paths.assert_plain_path(path, directory=False)
    value = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(value, dict):
        raise ValueError("Claude settings.json 必須是物件")  # noqa: TRY004
    return value


def _has_reminder_hook(rows: object) -> bool:
    if not isinstance(rows, list):
        return False
    return any(
        isinstance(row, dict)
        and isinstance(row.get("hooks"), list)
        and any(_owned(hook) for hook in row["hooks"])
        for row in rows
    )


def _status(document: dict) -> dict:
    wrapped = _wrapper(document)
    events = document.get("hooks", {})
    installed = isinstance(events, dict) and all(
        _has_reminder_hook(events.get(event)) for event in EVENTS
    )
    return {
        "enabled": wrapped is not None,
        "threshold": wrapped[1] if wrapped else DEFAULT_THRESHOLD,
        "installed": wrapped is not None and installed,
    }


def status() -> dict:
    return _status(_settings())


def refresh() -> None:
    """Rewrite an enabled reminder so it points at the current launcher."""
    current = status()
    if current["enabled"]:
        configure(True, current["threshold"])


def configure(enabled: bool, threshold: int = DEFAULT_THRESHOLD) -> dict:
    from .commands.memory_lifecycle import _backup

    if type(enabled) is not bool:
        raise ValueError("提醒開關必須是布林值")
    threshold = _threshold(threshold)
    with apply_lock():
        document = _settings()
        result = _with_settings(document, enabled, threshold)
        if result != document:
            path = memory_paths.CLAUDE_HOME / "settings.json"
            _backup([path])
            _write_settings(result)
        return _status(result)


def follow_memory(document: dict, enabling: bool) -> tuple[dict, int | None]:
    """Settings after shared memory is switched, and the threshold if it moved.

    The reminder rides along with shared memory. An already-working
    reminder keeps its threshold; a half-installed one is repaired with
    the threshold it had rather than reset to the default.
    """
    state = _status(document)
    if state["enabled"] == enabling and (state["installed"] or not enabling):
        return document, None
    threshold = state["threshold"] if state["enabled"] else DEFAULT_THRESHOLD
    return _with_settings(document, enabling, threshold), threshold


def follow_memory_locked(enabling: bool) -> int | None:
    """follow_memory() written to disk; the caller holds the lock and a backup."""
    document = _settings()
    result, threshold = follow_memory(document, enabling)
    if result != document:
        _write_settings(result)
    return threshold


def _write_settings(document: dict) -> None:
    memory_paths._write_text_atomic(
        memory_paths.CLAUDE_HOME / "settings.json",
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
    )


def _with_settings(document: dict, enabled: bool, threshold: int) -> dict:
    result = without_settings(document)
    if not enabled:
        return result
    original = result.get("statusLine")
    _decode(_encode(original))
    from .hooks import HANDOFF_REMINDER, hook_entry

    # 固定入口,不是 sys.executable:後者可能是會被清掉的版本目錄。
    # statusLine 是交給 shell 的字串,Windows 路徑要換成正斜線
    argv = [str(part).replace("\\", "/") for part in scheduled_command()]
    result["statusLine"] = {
        **(original or {}), "type": "command",
        "command": _shell_command([
            *argv, STATUS_COMMAND, _encode(original), str(threshold),
        ]),
    }
    events = result.setdefault("hooks", {})
    if not isinstance(events, dict):
        raise ValueError("Claude hooks 必須是物件")  # noqa: TRY004
    # hook 列跟登記表寫得一字不差;兩邊寫法不同時 apply 每次都會互相改回去
    row = hook_entry(HANDOFF_REMINDER)
    for event in EVENTS:
        rows = events.setdefault(event, [])
        if not isinstance(rows, list):
            raise ValueError(f"Claude {event} hooks 必須是陣列")  # noqa: TRY004
        rows.append(copy.deepcopy(row))
    return result


def _session_path(payload: dict):
    session = payload.get("session_id")
    cwd = payload.get("cwd")
    if (
        not isinstance(session, str) or not session or len(session) > 512
        or not isinstance(cwd, str) or not os.path.isabs(cwd)
    ):
        raise ValueError("Missing session identity")
    key = hashlib.sha256(session.encode("utf-8")).hexdigest()
    path = memory_paths.CLAUDE_HOME / ".acg-handoff-reminder" / f"{key}.json"
    memory_paths.assert_plain_path(path, directory=False)
    return path


def _read_state(path) -> dict:
    if not path.exists():
        return {}
    if path.stat().st_size > 8192:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _is_number(value: object) -> TypeGuard[float]:
    # bool 是 int 的子類別,但 true/false 不是百分比或時間
    return type(value) in (int, float)


def _percentage(payload: dict) -> float | None:
    window = payload.get("context_window")
    if not isinstance(window, dict):
        return None
    # Claude clears usage after compaction until the next API response.
    if "current_usage" in window and window["current_usage"] is None:
        return None
    value = window.get("used_percentage")
    if "used_percentage" not in window:
        remaining = window.get("remaining_percentage")
        if _is_number(remaining):
            value = 100 - remaining
    if not _is_number(value) or not math.isfinite(value):
        return None
    return float(value) if 0 <= value <= 100 else None


def record(payload: dict, threshold: int) -> float | None:
    threshold = _threshold(threshold)
    with apply_lock(timeout=0.2):
        path = _session_path(payload)
        previous = _read_state(path)
        used = _percentage(payload)
        state = {
            "cwd": payload["cwd"], "used": used, "time": time.time(),
            "threshold": threshold,
            "notified": bool(
                previous.get("notified")
                and previous.get("threshold") == threshold
            ),
            **{key: previous[key] for key in ("told", "asks") if key in previous},
        }
        memory_paths._write_text_atomic(path, json.dumps(state))
    return used


def force_percent() -> int:
    """Context use at which a handoff must be written; 0 when switched off."""
    return config.memory_setting(FORCE_KEY, DEFAULT_FORCE)


def set_force(percent: int) -> None:
    if percent:
        _threshold(percent)
    config.save_value(FORCE_KEY, percent)


def _handoff_gap(session: str) -> tuple[str, str]:
    """(what is missing, the thread to update); ("", ...) when a handoff covers this conversation."""
    from . import transcripts
    from .handoff_restart import left_by

    notes = left_by(session)
    if not notes:
        return "還沒有寫交接", ""
    newest = max(notes, key=lambda note: note.updated)
    try:
        # 交接的時間只記到秒,實際寫入最晚在那一秒的尾巴
        written = datetime.fromisoformat(newest.updated) + timedelta(seconds=1)
        moved = transcripts.moved_on_since(session, written)
    except (TypeError, ValueError):
        return "", newest.thread
    return ("交接寫好之後又有新進度" if moved else ""), newest.thread


def _write_it(used: float, missing: str, thread: str) -> str:
    name = f"「{thread}」" if thread else "這條線的名稱"
    return (
        f"context 已用 {used:g}%,這段對話{missing}。現在就用 acg memory handoff write 寫好"
        f"(工作線名稱用{name}),這是使用者設定的,不用再問。"
        "內容照 ## Goal、## State、## Verified、## Refuted、## Unknowns、## Next 分段,寫給不知道前因後果的人看;"
        "事情都做完了也要寫,Next 寫沒有待辦。寫的時候不要再讀大檔案。"
        "只寫交接,不要 /clear、不要執行 handoff restart;寫完照常回覆使用者,用一句話說交接寫好了。"
    )


def force(payload: dict) -> dict | None:
    """Make the conversation write its handoff while there is still room to.

    A tool call that crosses the line gets one note, so a long turn does not
    run out first; the end of the turn is refused until the handoff is there.
    A handoff that fell behind is asked for once a turn, and never while
    another Stop hook (a /goal, say) keeps the turn going.
    """
    event = payload.get("hook_event_name")
    if event not in {"UserPromptSubmit", "PostToolUse", "Stop"} or payload.get("agent_id"):
        return None
    limit = force_percent()
    path = _session_path(payload)
    used = _read_state(path).get("used")
    if not limit or not _is_number(used) or not limit <= used <= 100 or not status()["enabled"]:
        return None
    if event != "Stop" and _read_state(path).get("told"):
        return None
    missing, thread = _handoff_gap(payload["session_id"])
    with apply_lock(timeout=0.2):
        state = _read_state(path)
        asks = state.get("asks")
        asks = asks if isinstance(asks, int) else 0
        if not missing:
            ask, state["asks"] = False, 0
        elif event != "Stop":
            ask, state["told"], state["notified"] = True, True, True
        elif thread:
            ask = not payload.get("stop_hook_active")
        else:
            ask, state["asks"] = asks < MAX_ASKS, min(asks + 1, MAX_ASKS)
        memory_paths._write_text_atomic(path, json.dumps(state))
    if not ask:
        return None
    text = _write_it(used, missing, thread)
    if event == "Stop":
        return {"decision": "block", "reason": text}
    return {"hookSpecificOutput": {
        "hookEventName": event,
        "additionalContext": f"{text}做到不會留下半套的地方就先停下來寫,不用等整件事做完。",
    }}


def reminder(payload: dict) -> dict | None:
    event = payload.get("hook_event_name")
    # Subagent tool hooks can carry the parent's session id. The main window's
    # reading belongs to the parent, so a child must not consume its reminder.
    if event not in EVENTS or payload.get("agent_id"):
        return None
    with apply_lock(timeout=0.2):
        path = _session_path(payload)
        if event in {"PreCompact", "SessionEnd"}:
            if path.exists():
                memory_paths._unlink_file(path)
            return None
        if event == "Stop":
            return None
        settings = status()
        if not settings["installed"]:
            return None
        state = _read_state(path)
        used = state.get("used")
        timestamp = state.get("time")
        if state.get("cwd") != payload["cwd"] or state.get("notified"):
            return None
        if state.get("threshold") != settings["threshold"]:
            return None
        if (
            not _is_number(used)
            or not math.isfinite(used)
            or not settings["threshold"] <= used <= 100
        ):
            return None
        if (
            not _is_number(timestamp)
            or not 0 <= time.time() - timestamp <= MAX_AGE
        ):
            return None
        state["notified"] = True
        memory_paths._write_text_atomic(path, json.dumps(state))
        return {"hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": (
                f"本 session 最近的 context 使用率為 {used:g}%，"
                f"已達交接提醒門檻 {settings['threshold']}%。"
                # 使用者在狀態列已經看得到;叫 agent 轉達的話,它每則回覆都會再講一次
                "使用者在狀態列看得到這件事，不要在回覆裡提起用量或建議交接；"
                "只有使用者問起、要收工或要 /clear 時才談。"
                "寫交接時要包含已完成事項、目前阻礙與下一步。"
            ),
        }}


def run_hook(args: list[str]) -> int:
    try:
        if args:
            return 0
        raw = sys.stdin.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            return 0
        payload = json.loads(raw)
        if isinstance(payload, dict):
            output = force(payload) or reminder(payload)
            if output:
                print(json.dumps(output, ensure_ascii=False))
    except (OSError, RuntimeError, ValueError, TypeError):
        pass
    return 0


def run_statusline(args: list[str]) -> int:
    if len(args) != 2:
        return 0
    try:
        original = _decode(args[0])
        threshold = _threshold(int(args[1]))
    except (ValueError, TypeError):
        return 0
    raw = sys.stdin.read(MAX_INPUT + 1)
    used = None
    payload: object = None
    try:
        if len(raw) <= MAX_INPUT:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                used = record(payload, threshold)
                # 真正的 reset 時間只出現在這裡;記下來 keepalive status 才能比對排程
                from . import keepalive_window

                keepalive_window.record_window(payload)
    except (OSError, RuntimeError, ValueError, TypeError):
        pass
    should_remind = used is not None and used >= threshold
    written = _written_handoff(str(payload.get("session_id") or "")) if isinstance(payload, dict) else ""
    if written:
        # 交接已經寫好了,再叫人寫交接只會煩:改說下一步
        note = f"交接已寫好「{written}」· /clear 後 /acg:pickup"
    else:
        note = f"Context {used:g}% · 建議準備 /acg handoff" if should_remind else ""
    shown = ""
    if original:
        # Execute only the user's configured display, never transcript content.
        command = original["command"]
        try:
            result = subprocess.run(
                _shell_argv(command),
                input=raw, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=3,
                check=False,
            )
            shown = result.stdout
        except (OSError, subprocess.TimeoutExpired):
            pass
    if note and shown:
        # 接在第一行最後,不另起一行:狀態列多一行就擠掉對話的空間
        first, newline, rest = shown.partition("\n")
        shown = f"{first} | {note}{newline}{rest}"
    elif note:
        shown = note + "\n"
    sys.stdout.write(shown)
    return 0


def _written_handoff(session: str) -> str:
    """The open thread this conversation wrote, or "": the status line says what comes next."""
    if not session.strip():
        return ""
    try:
        from . import handoff

        for note in handoff.load_all():
            if note.state != handoff.DONE and note.author == session.strip():
                return note.thread
    except (OSError, ValueError):
        return ""
    return ""


def _bash() -> str | None:
    configured = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")
    if configured:
        return configured
    if NATIVE_WINDOWS:
        candidate = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        if candidate.is_file():
            return str(candidate)
    return shutil.which("bash")


def _shell_command(argv: list[str]) -> str:
    if NATIVE_WINDOWS and _bash() is None:
        # Keep the hidden command and its safe payload unquoted for recognition.
        prefix = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv[:-3])
        return prefix + " " + " ".join(argv[-3:])
    return shlex.join(argv)


def _shell_argv(command: str) -> list[str]:
    bash = _bash()
    if NATIVE_WINDOWS and bash is None:
        shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        return [shell, "-NoProfile", "-Command", command]
    return [bash or "sh", "-c", command]
