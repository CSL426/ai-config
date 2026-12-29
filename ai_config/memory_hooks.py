"""Machine-local hooks restoring the journal's project entry after migration."""

import contextlib
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from . import hooks, links, memory_journal, memory_paths, safety
from .paths import WINDOWS_MODE

COMMAND = "__memory-project-entry"
MARKER = "acg：檢查專案日誌入口"
EVENTS = ("SessionStart", "UserPromptSubmit")


def _owned(hook: object) -> bool:
    return hooks.owned_by(hook, MARKER)


def without_hooks(document: dict) -> dict:
    """Only this feature's entries; the registry owns the general pass."""
    return hooks.without_one(document, hooks.MEMORY_ENTRY)


def preserve_hooks(source: dict, target: dict) -> dict:
    return hooks.preserve_one(source, target, hooks.MEMORY_ENTRY)


def settings_path() -> Path:
    return memory_paths.CLAUDE_HOME / "settings.json"


def settings_text(*, enabling: bool) -> str | None:
    path = settings_path()
    memory_paths.assert_plain_path(path, directory=False)
    original = path.read_text(encoding="utf-8-sig") if path.exists() else None
    document = json.loads(original) if original is not None else {}
    if not isinstance(document, dict):
        # The lifecycle reports invalid persisted configuration as ValueError.
        raise ValueError("Claude settings.json must contain an object")  # noqa: TRY004
    if enabling and hooks.current(document, hooks.MEMORY_ENTRY):
        return original
    result = without_hooks(document)
    if enabling:
        # 跟登記表同一份定義:兩邊各寫一套,refresh 就會把對的改成錯的
        row = hooks.hook_entry(hooks.MEMORY_ENTRY)
        events = result.setdefault("hooks", {})
        if not isinstance(events, dict):
            raise ValueError("Claude hooks must contain an object")
        for event in EVENTS:
            rows = events.setdefault(event, [])
            if not isinstance(rows, list):
                raise ValueError(f"Claude {event} hooks must contain an array")  # noqa: TRY004
            rows.append(json.loads(json.dumps(row)))
    if result == document:
        return original
    if not result and not enabling:
        return None
    return json.dumps(result, ensure_ascii=False, indent=2) + "\n"


def install(*, enabling: bool) -> None:
    path = settings_path()
    text = settings_text(enabling=enabling)
    if text is None:
        if path.exists():
            memory_paths._unlink_file(path)
    elif not path.exists() or path.read_text(encoding="utf-8-sig") != text:
        memory_paths._write_text_atomic(path, text)


def _from_msys_path(text: str) -> "str | None":
    """``/c/Users/x`` -> ``c:\\Users\\x``, or None when it is not that shape.

    The plugin writes the notice from Git Bash, where the journal is spelled
    the MSYS way. Windows cannot open that spelling and normalises it to a
    path on the current drive, so neither comparison below ever matches it.
    """
    # Windows 的 Path() 會先把 / 換成 \,所以兩種分隔符都要認得
    match = re.fullmatch(r"[/\\]([A-Za-z])([/\\].*)?", text)
    if not match:
        return None
    rest = match[2] or "\\"
    return f"{match[1]}:{rest}".replace("/", "\\")


def _notice_points_at(spelled: Path, target: Path) -> bool:
    """Whether the notice names the journal, however it spells the path.

    Three spellings reach this: the real path, the ~/.claude/shared-memory
    link acg knows the directory behind, and the MSYS path Git Bash writes.
    """
    candidates = [spelled]
    if WINDOWS_MODE:
        translated = _from_msys_path(str(spelled))
        if translated is not None:
            candidates.append(Path(translated))
    for candidate in candidates:
        if links._path_identity(candidate, target):
            return True
        try:
            if os.path.samefile(candidate, target):
                return True
        except OSError:
            continue
    return False


def repair_entry(root: Path) -> bool:
    """Repair only a completed migration; the plugin owns the actual move."""
    root = memory_paths.project_root(root)
    memory_paths.assert_plain_path(root, directory=True)
    entry = memory_journal.project_entry(root)
    if entry is None:
        return False
    state, detail = memory_journal.journal_state(root)
    if state not in {"local", "adopted"}:
        return False
    target = Path(detail)
    memory_paths.assert_plain_path(target, directory=True)
    if not target.is_dir():
        return False
    if safety.is_reparse_point(entry):
        if links._path_identity(links._reparse_target(entry), target):
            return False
        raise RuntimeError(f"專案日誌入口指向其他位置，保留原狀：{entry}")
    memory_paths.assert_plain_path(entry, directory=True)
    metadata = {}
    if entry.exists():
        for path in entry.iterdir():
            memory_paths.assert_plain_path(path, directory=False)
            if path.name not in {memory_journal.MIGRATED_NOTE, ".gitignore"}:
                raise RuntimeError(f"專案日誌仍有未搬移內容：{path}")
            metadata[path.name] = path.read_bytes()
        note = metadata.get(memory_journal.MIGRATED_NOTE)
        # 空資料夾(remember 先建的、或搬完只剩殼)沒有東西會丟,不必有搬移通知
        if note is None and metadata:
            raise RuntimeError(f"專案日誌沒有有效搬移通知：{entry}")
        lines = note.decode("utf-8").splitlines() if note is not None else []
        if note is not None and (
            len(lines) != 3
            or lines[0] != "Memory data migrated to:"
            or lines[2] != "This directory is now empty; you may delete it."
            or not _notice_points_at(Path(lines[1].strip()), target)
        ):
            raise RuntimeError(f"專案日誌搬移通知不符目的地：{entry}")
    # Google Drive 的 G: 這類磁碟建不了連結:每則訊息都試一次又失敗,只會一直報錯。
    # 先用一個暫名試，不行就安靜略過，原本的 .remember 一點都不動
    if not memory_journal.links_supported(entry.parent, target):
        return False
    parked = None
    linked = False
    try:
        if entry.exists():
            parked = entry.with_name(f".remember.acg-{uuid.uuid4().hex}")
            entry.rename(parked)
            if _metadata(parked) != metadata:
                raise RuntimeError("專案日誌在修復時已有變動")
        memory_journal._create_journal_link(target, entry)
        linked = True
        # 要在連結建好後才問 git:專案 .gitignore 常寫 `.remember/`,
        # 只忽略目錄,換成連結後就不再命中
        exclude = memory_journal.project_git_exclude(root)
        if exclude is not None:
            memory_paths.assert_plain_path(exclude[0], directory=False)
            memory_paths._write_text_atomic(*exclude)
    except (OSError, RuntimeError, ValueError) as failure:
        try:
            if linked:
                memory_journal._remove_journal_link(entry, target)
            if parked is not None:
                if os.path.lexists(entry):
                    raise RuntimeError(f"入口已有外部修改；原目錄保留於 {parked}")
                parked.rename(entry)
        except (OSError, RuntimeError) as restore:
            raise memory_journal.JournalRecoveryError(str(restore)) from failure
        raise
    if parked is not None:
        # The parked folder is private to this repair. Never recursively delete
        # it if another writer has added anything after the initial check.
        if _metadata(parked) != metadata:
            raise memory_journal.JournalRecoveryError(f"原目錄有外部修改，保留於 {parked}")
        for name in metadata:
            (parked / name).unlink()
        parked.rmdir()
    return True


def _metadata(path: Path) -> dict[str, bytes]:
    result = {}
    for child in path.iterdir():
        memory_paths.assert_plain_path(child, directory=False)
        result[child.name] = child.read_bytes()
    return result


def _announce_failed_autopush(value: dict) -> None:
    """Tell a new Claude session that last night's memory push did not happen.

    SessionStart output becomes the session's context; UserPromptSubmit
    output would repeat on every prompt, so only the start says it.
    """
    if value.get("hook_event_name") != "SessionStart":
        return
    from .autopush import last_failure

    failure = last_failure()
    if not failure:
        return
    paths = "、".join(failure["paths"][:3])
    print(
        f"acg:共用記憶上次自動上傳失敗({failure['when'][:16].replace('T', ' ')} UTC):"
        f"{failure['reason']}{'(' + paths + ')' if paths else ''}。"
        "請告訴使用者;處理後執行 acg memory push,成功就會清掉這筆紀錄。"
    )


def _announce_held_notes(value: dict) -> None:
    """Notes left out of the memory push stay here until someone looks at them."""
    if value.get("hook_event_name") != "SessionStart":
        return
    from .autopush import HELD_NOTE_ADVICE, allow_command, held_notes

    held = held_notes()
    if not held:
        return
    paths = "、".join(held[:3])
    more = f" 等 {len(held)} 個" if len(held) > 3 else ""
    print(
        f"acg:共用記憶有筆記疑似含憑證,沒有上傳,其他筆記照常同步({paths}{more})。"
        "先自己讀那幾份,找出觸發的那一行。看得出是佔位值(例如 =unused、=foo)就把值改寫成"
        " <unused> 這種尖括號寫法再推,不需要放行;是說明文字或規則字面就跟使用者說明,"
        "請使用者原封不動貼上最後一行放行(放行是使用者的決定,agent 不要替他執行)。像真金鑰"
        f"或讀不到時才請使用者確認:{HELD_NOTE_ADVICE}。處理後這則提醒就不會再出現。\n"
        f"{allow_command(held)}"
    )


def _announce_conflict_copies(value: dict) -> None:
    """Notes sync could not merge wait next to the original until a person does."""
    if value.get("hook_event_name") != "SessionStart":
        return
    from .note_merge import conflict_copies

    copies = conflict_copies()
    if not copies:
        return
    shown = "、".join(copies[:3])
    more = f" 等 {len(copies)} 份" if len(copies) > 3 else ""
    print(
        f"acg:共用記憶有同步時無法自動合併的筆記衝突副本({shown}{more})。"
        "原檔是遠端的版本,副本是某台機器當時的版本,兩邊的內容都還在。"
        "請告訴使用者;把副本裡需要的內容併回原檔(原檔已不在就看是否該保留成新筆記)後刪掉副本,"
        "再執行 acg memory push,這則提醒就不會再出現。"
    )


def _announce_failed_autoupdate(value: dict) -> None:
    """Same for the daily update: a tool left behind is silent otherwise."""
    if value.get("hook_event_name") != "SessionStart":
        return
    from .autoupdate import failures

    when, failed = failures()
    if not failed:
        return
    names = ";".join(f"{step.name}:{step.note}" for step in failed)
    what = "有步驟失敗" if any(not step.ok for step in failed) else "有工具需要處理"
    print(
        f"acg:上次自動更新{what}({when[:16].replace('T', ' ')} UTC):{names}。"
        + ("請告訴使用者。封存將在下次夜間更新後再執行。" if any(step.name == "Codex 封存" for step in failed)
           else "請告訴使用者;處理後執行 acg autoupdate run,全部成功就會清掉這筆紀錄。")
    )


def _announce_reset_credits(value: dict, now: datetime | None = None) -> None:
    """Say when a Codex reset coupon is about to expire or the weekly quota is nearly gone.

    Reads only what keepalive last recorded: no network call at session start.
    `now` is for tests: records built around a fixed date expire on the real clock.
    """
    if value.get("hook_event_name") != "SessionStart":
        return
    from . import keepalive_limits

    now = now or datetime.now(UTC)
    lines = []
    for home, record in sorted(keepalive_limits.read_json(keepalive_limits.limits_path()).items()):
        lines.extend(f"{home}:{alert}" for alert in keepalive_limits.reset_reminders(record, now)[1])
    if lines:
        print(
            f"acg:Codex 重置券提醒({';'.join(lines)})。"
            "請告訴使用者;兌換由使用者自己決定,agent 不要代為兌換。"
        )


def _session_name(value: dict) -> None:
    """Remind an unnamed long-running session to take a name; keep herdr's pane name in step."""
    from . import session_naming

    try:
        line = session_naming.nudge(value)
        if line:
            print(line)
        session_naming.sync_herdr(value)
    except (OSError, ValueError):
        # 取名只是提醒,失敗不能擋住日誌入口的修復
        pass


def _announce_failed_repos(value: dict) -> None:
    """A repo the nightly sync stopped on stays stopped until someone looks."""
    if value.get("hook_event_name") != "SessionStart":
        return
    from .repos import failures

    failed = failures()
    if not failed:
        return
    names = ";".join(f"{repo}:{result.get('note', '')}" for repo, result in failed[:3])
    print(
        f"acg:每晚 repo 同步有 {len(failed)} 個停下來了:{names}。"
        "請告訴使用者;處理後執行 acg repos sync <路徑>,成功就會清掉這筆紀錄。"
    )


def _announce_failed_agent_restarts(value: dict) -> None:
    """Tell a new session when a previous stale-agent restart failed."""
    if value.get("hook_event_name") != "SessionStart":
        return
    from .agents_restart import forget_closed_panes

    failed = forget_closed_panes()
    if not failed:
        return
    summary = ";".join(
        f"{pane}({info.get('kind', '')}):{info.get('reason', '')}"
        for pane, info in sorted(failed.items())[:3]
    )
    print(
        f"acg:上次自動重開舊版 agent 窗格有 {len(failed)} 個失敗({summary})。"
        "請告訴使用者檢查該窗格;處理後執行 acg agents restart <窗格>,成功就會清掉這筆紀錄。"
    )


def _announce_broken_hooks(value: dict) -> None:
    """A hook whose script is gone fails without a word in Codex and Antigravity."""
    if value.get("hook_event_name") != "SessionStart":
        return
    from . import remember_hosts, shared_hooks

    with contextlib.suppress(OSError, RuntimeError, ValueError):
        remember_hosts.refresh_agy()
    broken = shared_hooks.broken_hooks()
    if not broken:
        return
    summary = ";".join(f"{tool}:{script}" for tool, script in broken[:3])
    more = f" 等 {len(broken)} 個" if len(broken) > 3 else ""
    print(
        f"acg:有 hook 指到不存在的腳本,跑了也沒作用({summary}{more})。"
        "請告訴使用者;共用 hook 執行 acg hooks sync 更新路徑,其他的要改設定或重裝那個外掛。"
    )


def _look_after_helpers(value: dict) -> None:
    """A reboot or a killed process leaves one-shot helpers with nobody to close them."""
    if value.get("hook_event_name") != "SessionStart" or not os.environ.get("HERDR_PANE_ID"):
        return
    from . import helper_watch, pane_agents, pane_driver, session_notices

    with contextlib.suppress(OSError, RuntimeError, ValueError, pane_driver.PaneError):
        # 窗格裡的 Claude 自己跑 claude -p 時,子行程也帶著這格的編號,不能當成老大換了對話
        # Codex 和 agy 的開場提醒也走這裡(例如 Claude 裡跑 codex exec),它們的對話編號更不是老大的
        own = value.get(session_notices.CALLER, "claude") == "claude"
        own = own and session_notices.is_the_panes_own(pane_agents.CLAUDE)
        helper_watch.ensure_running(str(value.get("session_id") or "") if own else "")


def _announce_missed_pickups(value: dict) -> None:
    """A pane cleared for a handoff but never picked up looks like a fresh, idle one."""
    if value.get("hook_event_name") != "SessionStart":
        return
    from .handoff_restart import missed_pickups

    missed = missed_pickups()
    if not missed:
        return
    summary = ";".join(
        f"窗格 {pane} 的「{'、'.join(threads)}」:{reason}" for pane, threads, reason in missed[:3]
    )
    print(
        f"acg:有 {len(missed)} 個窗格沒有完成「清空後接手」({summary})。"
        "交接都還在。請告訴使用者到該窗格執行 /acg:pickup <線名>;接走後這則提醒就不會再出現。"
    )


def _announce_pending_config(value: dict) -> None:
    if value.get("hook_event_name") != "SessionStart":
        return
    from .pending_config import pending

    try:
        commits = pending()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return
    if commits:
        print(
            f"acg:共用設定有 {len(commits)} 次更新，這台還沒套用（最早 {min(commits.values())[5:]}）。"
            "請告訴使用者先用 acg status 看差異，確認本機有沒有還沒推的修改，再用 acg apply 套用。"
        )


def _announce_stale_agent(value: dict) -> None:
    """Tell a session in a herdr pane that its own Claude is not the installed one.

    A fresh process is never old; this speaks after `/clear`, a compact or a
    resume in a process that outlived an update.
    """
    if value.get("hook_event_name") != "SessionStart":
        return
    from . import pane_agents, session_notices

    try:
        line = session_notices.stale_line(pane_agents.CLAUDE)
    except (OSError, RuntimeError, ValueError):
        # 只是提醒,失敗不能擋住日誌入口的修復
        return
    if line:
        print(line)


def _rc_autostart(value: dict, data_dir: Path) -> None:
    """In a herdr pane without Remote Control, schedule `/remote-control` when enabled."""
    if value.get("hook_event_name") != "SessionStart":
        return
    from . import rc_autostart

    with contextlib.suppress(OSError, RuntimeError, ValueError):
        # 自動開 RC 只是輔助,失敗不能擋住日誌入口的修復
        rc_autostart.maybe_schedule(value, data_dir=data_dir)


# 跟工具無關的開場提醒:Claude 的 hook 跑這份,Codex 與 Antigravity 經 __agent-notices 跑同一份
SESSION_NOTICES = (
    _announce_pending_config,
    _announce_failed_autopush,
    _announce_held_notes,
    _announce_conflict_copies,
    _announce_failed_autoupdate,
    _announce_failed_agent_restarts,
    _announce_missed_pickups,
    _look_after_helpers,
    _announce_broken_hooks,
    _announce_failed_repos,
    _announce_reset_credits,
)


def run(args: list[str]) -> int:
    """Hook entry point: no transcript reads or provider updates.

    It prints only to report a failed nightly memory push, tool update,
    agent restart, or repo sync at session start, or that this session's
    own pane runs a binary other than the installed one.
    """
    from .locking import apply_lock

    try:
        if len(args) != 1 or Path(args[0]) != memory_paths.SCRIPT_DIR:
            return 0
        payload = sys.stdin.read(4 * 1024 * 1024 + 1)
        if len(payload) > 4 * 1024 * 1024:
            return 0
        value = json.loads(payload)
        if not isinstance(value, dict) or not isinstance(value.get("cwd"), str):
            return 0
        for notice in SESSION_NOTICES:
            notice(value)
        _announce_stale_agent(value)
        _session_name(value)
        _rc_autostart(value, Path(args[0]))
        root = Path(value["cwd"])
        if not root.is_absolute() or not root.is_dir():
            return 0
        if (
            memory_paths.link_state()[0] != "ok"
            or memory_journal.journal_config_state()[0] != "ours"
            or not memory_paths.has_block(memory_paths._read_text(memory_paths.live_rules_path()))
        ):
            return 0
        lock = apply_lock(timeout=2)
        try:
            lock.__enter__()
        except TimeoutError:
            # 別的 acg 正拿著鎖(apply、同一則訊息的交接提醒 hook):這次不修,下則訊息再修。
            # 只放過拿鎖逾時;修復本身的錯誤照樣要報(2026-11-18 一台 Windows)
            return 0
        try:
            memory_paths.preflight_memory()
            repair_entry(root)
        finally:
            lock.__exit__(None, None, None)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"acg：專案日誌入口未修復：{exc}", file=sys.stderr)
        return 1
    return 0
