"""Structured GUI memory/apply operations and single-use review lifecycle."""

import contextlib
import io
import secrets
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from . import herdr, memory_index, memory_journal, memory_paths, paths, review
from .applyplan import ApplyPlan, StalePreview
from .locking import apply_lock


def _keepalive_state() -> dict:
    """Never let the scheduler take down the whole memory page."""
    blank = {"installed": False, "times": [], "model": "", "ccs": "",
             "recent": [], "tools": {}, "window": None}
    try:
        from . import (
            keepalive_limits,
            keepalive_scheduler,
            keepalive_settings,
            keepalive_window,
        )

        tools = {}
        for name in keepalive_settings.TOOLS:
            settings = keepalive_settings.load(name)
            tools[name] = {"installed": keepalive_scheduler.installed(name),
                           "times": list(settings.times),
                           "recent": keepalive_window.last_runs(tool=name),
                           "accounts": keepalive_window.last_by_account(name),
                           # codex 各帳號的週額度與額度用完後排定的單獨喚醒
                           "notes": keepalive_limits.account_notes() if name == "codex" else {}}
        first = tools[keepalive_settings.DEFAULT_TOOL]
        return {"installed": first["installed"], "times": first["times"],
                "model": keepalive_settings.load().model, "ccs": keepalive_scheduler.existing_ccs(),
                "recent": first["recent"], "tools": tools,
                "window": _keepalive_window(first["times"])}
    except (ImportError, OSError, RuntimeError, ValueError):
        return blank


def _keepalive_window(times) -> "dict | None":
    """The window Claude last reported, beside the time it should have started."""
    from datetime import datetime

    from . import keepalive_window

    window = keepalive_window.current_window()
    if window is None:
        return None
    start, reset = window
    now = datetime.now().astimezone()
    return {"start": f"{start:%H:%M}", "reset": f"{reset:%H:%M}",
            "drift": keepalive_window.drift(start, tuple(times), now)}


def _handoff_threads() -> list:
    """Every live thread, with what `handoff list` shows for it.

    The page had the reminder switch and no threads at all, so a stale
    claim or a thread gone quiet for days was invisible there.
    """
    try:
        from . import handoff

        notes = [note for note in handoff.load_all() if note.state != handoff.DONE]
        return [{"thread": note.thread, "project": note.project, "state": note.state,
                 "age": handoff.age_text(note),
                 "stale": handoff.is_stale(note),
                 "summary": handoff.summary(note.body)} for note in notes]
    except (ImportError, OSError, RuntimeError, ValueError):
        return []


def _autopush_state() -> dict:
    """Never let a scheduler hiccup take down the whole memory page."""
    blank = {"installed": False, "last_push": "", "last_failure": None, "reason": "",
             "slot": "", "host": "", "others": []}
    try:
        from . import autopush, schedule_table

        state = autopush.status()
        host = schedule_table.host_name()
        table = schedule_table.load()
        mine = table.hosts.get(host)
        others = [
            {"host": name, "slot": str(slot)}
            for name, slot in sorted(table.hosts.items())
            if name != host
        ]
        return {"installed": state["installed"], "scheduled": state["scheduled"],
                "last_push": state["last_push"],
                "last_failure": state["last_failure"],
                "reason": state["reason"], "host": host,
                "slot": str(mine) if mine else "", "others": others}
    except (ImportError, OSError, RuntimeError, ValueError):
        # 排程查詢壞掉不該讓整個記憶頁打不開
        return blank


def _autoupdate_state() -> dict:
    try:
        from . import autoupdate

        return autoupdate.status()
    except (ImportError, OSError, RuntimeError, ValueError):
        return {"installed": False, "time": "", "last_run": "", "steps": []}


def _remote_control_state() -> dict:
    """`agents rc`: whether herdr's Claude panes get Remote Control, and whether the hook that does it is here."""
    from . import hooks, rc_autostart

    try:
        hook = hooks.installed(hooks.read_settings(), hooks.MEMORY_ENTRY)
    except (OSError, RuntimeError, ValueError):
        hook = False
    return {"enabled": rc_autostart.enabled(), "hook": hook}


def _folder_dialog():
    import webview  # pyright: ignore[reportMissingImports]  # optional [gui] extra

    if not webview.windows:
        raise RuntimeError("沒有可用的原生視窗")
    return webview.windows[0].create_file_dialog(webview.FileDialog.FOLDER)


def _typed_folder(path) -> list:
    """A folder typed into the browser page, held to what a dialog would return."""
    if not isinstance(path, str) or "\0" in path:
        raise ValueError("請輸入資料夾的完整路徑")
    if not path.strip():
        return []
    chosen = Path(path.strip()).expanduser()
    if not chosen.is_absolute() or not chosen.is_dir():
        raise ValueError(f"找不到這個資料夾:{path}")
    return [str(chosen)]


def outcome(code=0, output="", error=None, backup=None, recovery=False):
    return {"code": code, "output": output, "error": error,
            "backup_path": str(backup) if backup else None,
            "recovery_required": recovery}


def _handoff_reminder_state() -> dict:
    try:
        from . import handoff_reminder

        return {**handoff_reminder.status(), "reason": ""}
    except (OSError, RuntimeError, ValueError) as exc:
        return {"enabled": False, "threshold": 70, "installed": False,
                "reason": str(exc)}


def _remember_hosts_state() -> dict:
    from . import remember_hosts

    result = {}
    for host in remember_hosts.HOSTS:
        try:
            found = remember_hosts.state(host)
            result[host] = {"available": remember_hosts.available(host),
                            "installed": found.installed, "version": found.version,
                            "trusted": found.trusted, "detail": found.detail}
        except (OSError, RuntimeError, ValueError) as exc:
            result[host] = {"available": remember_hosts.available(host),
                            "installed": False, "version": "", "trusted": None,
                            "detail": str(exc)}
    return result


def _shared_hooks_state() -> list:
    """Each shared hook and whether Codex and Antigravity get it; read-only."""
    from . import shared_hooks

    result = []
    try:
        defined, _broken = shared_hooks.load_readable()
        homes = shared_hooks.codex_homes()
    except (OSError, RuntimeError, ValueError):
        return result
    for hook in [*defined, *shared_hooks.builtin_hooks()]:
        untrusted = [] if hook.unsupported("codex") else [
            home.name for home in homes
            if (home / "hooks.json").is_file() and not shared_hooks.codex_trusted(home, hook)
        ]
        result.append({"name": hook.name, "event": hook.event, "matcher": hook.matcher,
                       "codex": hook.unsupported("codex"), "agy": hook.unsupported("agy"),
                       "codex_untrusted": untrusted,
                       "builtin": shared_hooks.is_builtin(hook.name)})
    return result


def failure(exc):
    recovery = getattr(exc, "recovery_required", False)
    if recovery:
        error = "ROLLBACK_FAILED"
    elif isinstance(exc, StalePreview):
        error = "STALE_PREVIEW"
    elif isinstance(exc, ValueError):
        error = "INVALID_ARGUMENT"
    elif isinstance(exc, TimeoutError):
        error = "BUSY"
    elif isinstance(exc, OSError):
        error = "IO_ERROR"
    elif "Refusing" in str(exc) or "reparse" in str(exc):
        error = "UNSAFE_PATH"
    else:
        error = "CONFLICT"
    return outcome(1, str(exc), error, getattr(exc, "backup_path", None), recovery)


class ManagementApi:
    # GuiApi 建立鎖並提供 _run_captured;這裡只宣告給型別檢查器看
    _lock: threading.Lock

    if TYPE_CHECKING:
        def _run_captured(
            self,
            argv: "list[str]",
            answer_prompt: "Callable[[str], str] | None" = None,
            prompt_reviews: "list[str] | None" = None,
        ) -> dict: ...

    def _init_management(self):
        self._pending = None
        self._project = None
        self._locations = {}
        self._push_identity = None

    def _discard_previews(self):
        pending = self._pending
        self._pending = None
        self._push_preview = None
        self._push_identity = None
        if pending and pending["kind"] == "apply":
            pending["plan"].close()

    def _ensure_configured(self):
        if paths.CONFIG_ERROR or not (paths.SCRIPT_DIR / "claude").is_dir():
            raise ValueError(paths.CONFIG_ERROR or "請先設定資料庫")

    def _project_path(self, token):
        if not isinstance(token, str) or not self._project:
            raise StalePreview("請先選擇本機專案")
        expected, root, key, repository = self._project
        if (not secrets.compare_digest(token, expected)
                or str(paths.SCRIPT_DIR) != repository or not root.is_dir()
                or memory_paths.project_root(root) != root
                or memory_paths.project_key(root) != key):
            raise StalePreview("專案位置或遠端已變動，請重新選擇")
        return root

    def cancel_preview(self, token):
        if not isinstance(token, str):
            return outcome(1, "無效的預覽", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            current = self._pending["token"] if self._pending else ""
            push = self._push_preview[0] if self._push_preview else ""
            if token and (secrets.compare_digest(token, current)
                          or secrets.compare_digest(token, push)):
                self._discard_previews()
            return outcome(output="已取消預覽，尚未提交或上傳。")
        finally:
            self._lock.release()

    def select_project(self, path=None):
        """One folder serves the project's memory and its deploy panel.

        Choosing it twice, once per panel, let the two drift apart. The
        browser page has no folder dialog (and may be on another machine),
        so it passes the path typed in instead.
        """
        result = {"cancelled": False, "project_token": None, "root": None,
                  "memory_root": None, "key": None, "stable": False}
        if not self._lock.acquire(blocking=False):
            return {**result, **outcome(1, "另一個動作正在執行", "BUSY")}
        try:
            self._ensure_configured()
            selected = _typed_folder(path) if path is not None else _folder_dialog()
            if not selected:
                return {**result, **outcome(), "cancelled": True}
            return {**result, **self._choose_project(Path(selected[0]))}
        except Exception as exc:  # noqa: BLE001 - native chooser errors vary by OS
            return {**result, **failure(exc)}
        finally:
            self._lock.release()

    def _choose_project(self, chosen):
        root = chosen.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("請選擇專案資料夾")
        # 記憶跟 Claude Code 的專案鍵值走(worktree 歸到主 checkout);
        # 部署跟 CLI 的 acg deploy 一樣寫進選的資料夾本身
        memory_root = memory_paths.project_root(root)
        key = memory_paths.project_key(memory_root)
        token = secrets.token_urlsafe(24)
        self._discard_previews()
        self._project = (token, memory_root, key, str(paths.SCRIPT_DIR))
        self._deploy_project = (token, root, str(paths.SCRIPT_DIR))
        return {**outcome(), "project_token": token, "root": str(root),
                "memory_root": str(memory_root), "key": key.key, "stable": key.stable}

    def select_skill_directory(self, path=None):
        result = {"cancelled": False, "path": None}
        if not self._lock.acquire(blocking=False):
            return {**result, **outcome(1, "另一個動作正在執行", "BUSY")}
        try:
            self._ensure_configured()
            selected = _typed_folder(path) if path is not None else _folder_dialog()
            if not selected:
                return {**result, **outcome(), "cancelled": True}
            # Keep links visible so the CLI can reject unsafe source paths.
            chosen = Path(selected[0])
            if not chosen.is_absolute() or not chosen.is_dir():
                raise ValueError("請選擇技能資料夾")
            return {**result, **outcome(), "path": str(chosen)}
        except Exception as exc:  # noqa: BLE001 - native chooser errors vary by OS
            return {**result, **failure(exc)}
        finally:
            self._lock.release()

    def add_skill(self, source):
        if (not isinstance(source, str) or not source.strip()
                or "\0" in source or not Path(source).is_absolute()):
            return outcome(1, "請選擇有效的技能資料夾完整路徑", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            self._ensure_configured()
            self._discard_previews()
            return self._run_captured(["skill", "add", source])
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def onboarding_info(self):
        """What a new machine still has to do; the home page shows it until done."""
        from . import applied_state

        blank = {"configured": False, "repo_empty": False, "applied": True,
                 "memory": False, "autopush": False, "autoupdate": False}
        if paths.CONFIG_ERROR or not (paths.SCRIPT_DIR / "claude").is_dir():
            return blank
        try:
            memory = memory_index.inspect(paths.HOME).enabled
        except (OSError, RuntimeError, ValueError):
            memory = False
        return {"configured": True,
                "repo_empty": not applied_state.repo_has_config(paths.SCRIPT_DIR),
                "applied": applied_state.has_record(),
                "memory": memory,
                "autopush": bool(_autopush_state()["installed"]),
                "autoupdate": bool(_autoupdate_state()["installed"])}

    def memory_info(self, project_token=None):
        empty = {"data_root": str(paths.SCRIPT_DIR), "shared_path": str(paths.MEMORY_LINK),
                 "shared_status": "missing", "tracked": False, "git_status": "untracked",
                 "index_unlisted": [], "index_dangling": [], "secret_notes": [],
                 "conflict_copies": [], "index_duplicated": [], "large_notes": [],
                 "duplicate_keys": [],
                 "keepalive": {"installed": False, "times": [], "model": "",
                               "ccs": "", "recent": [], "window": None},
                 "handoffs": [],
                 "autopush": {"installed": False, "last_push": "", "reason": "",
                              "slot": "", "host": "", "others": []},
                 "autoupdate": {"installed": False, "time": "", "last_run": "", "steps": []},
                 "remote_control": {"enabled": False, "hook": False},
                 "handoff_reminder": None, "remember_hosts": None, "shared_hooks": [],
                 "changed_paths": [], "entries": [], "project": None, "locations": [],
                 "actions": {action: {"allowed": False, "reason": "請先設定資料庫"}
                             for action in ("enable", "disable", "adopt", "release", "push")}}
        if not self._lock.acquire(blocking=False):
            return {**empty, **outcome(1, "另一個動作正在執行", "BUSY")}
        try:
            if paths.CONFIG_ERROR or not (paths.SCRIPT_DIR / "claude").is_dir():
                return {**empty, **outcome(1, "請先設定資料庫", "NOT_CONFIGURED")}
            project = self._project_path(project_token) if project_token is not None else None
            state = memory_index.inspect(project or paths.HOME)
            entries = []
            for tool, path in (("claude", memory_paths.live_rules_path()),
                               ("codex", memory_paths.codex_rules_path()),
                               ("agy", memory_paths.agy_rules_path())):
                if tool == "agy" and not memory_paths.agy_present():
                    continue
                entry = memory_index.entry_status(path)
                entries.append({"tool": tool, "path": path.as_posix(),
                                "status": entry["status"], "reason": entry["reason"],
                                "cli_installed": bool(shutil.which(tool))})
            from .memory_plan import plan

            actions = {}
            for action in ("enable", "disable", "adopt", "release"):
                if action in ("adopt", "release") and project is None:
                    actions[action] = {"allowed": False, "reason": "請先選擇本機專案"}
                    continue
                try:
                    candidate = plan(action, project if action in ("adopt", "release") else None)
                    actions[action] = {"allowed": bool(candidate.changes),
                                       "reason": "" if candidate.changes else "已一致"}
                except (OSError, RuntimeError, ValueError) as exc:
                    actions[action] = {"allowed": False, "reason": str(exc)}
            actions["push"] = {"allowed": state.changes is not None,
                               "reason": "" if state.changes is not None else "記憶尚未納入 Git"}
            locations = []
            self._locations = {}
            candidates = [("全域記憶", state.directory)]
            if project is not None:
                candidates += [("專案記憶", state.project_dir),
                               ("專案日誌", memory_journal.project_journal_dir(state.project))]
            for label, location in candidates:
                token = secrets.token_urlsafe(24)
                self._locations[token] = (location, str(paths.SCRIPT_DIR), project_token)
                locations.append({"label": label, "path": str(location), "token": token})
            return {**empty, **outcome(),
                    "shared_status": state.link if state.link in ("ok", "missing") else "conflict",
                    "tracked": state.changes is not None,
                    "git_status": "untracked" if state.changes is None else "dirty" if state.changes else "clean",
                    "changed_paths": state.changes or [], "entries": entries, "actions": actions,
                    "index_unlisted": state.index_unlisted,
                    "index_dangling": state.index_dangling,
                    "secret_notes": state.secret_notes,
                    "conflict_copies": state.conflict_copies,
                    "index_duplicated": state.index_duplicated,
                    "large_notes": [f"{name}（{size / 1024:.0f} KB）"
                                    for name, size in state.large_notes],
                    "duplicate_keys": [" ↔ ".join(keys) for keys in state.duplicate_keys],
                    "autopush": _autopush_state(),
                    "autoupdate": _autoupdate_state(),
                    "remote_control": _remote_control_state(),
                    "keepalive": _keepalive_state(),
                    "handoffs": _handoff_threads(),
                    "handoff_reminder": _handoff_reminder_state(),
                    "remember_hosts": _remember_hosts_state(),
                    "shared_hooks": _shared_hooks_state(),
                    "locations": locations,
                    "project": {"root": str(project), "key": state.project.key,
                                "stable": state.project.stable, "memory_path": str(state.project_dir),
                                "journal_path": str(memory_journal.project_journal_dir(state.project)),
                                "journal_status": state.journal, "remember_installed": state.remember}
                    if project else None}
        except (OSError, RuntimeError, ValueError) as exc:
            return {**empty, **failure(exc)}
        finally:
            self._lock.release()

    def codex_hook_review(self):
        """The hooks each Codex account still waits on.

        Apart from memory_info because it starts Codex once per account;
        read-only, so it does not take the action lock.
        """
        from .codex_hook_trust import review_state

        try:
            return review_state()
        except (OSError, RuntimeError, ValueError):
            return []

    def set_handoff_reminder(self, enabled, threshold=70):
        """Configure the Claude Code reminder under the GUI action lock."""
        if (not isinstance(enabled, bool) or type(threshold) is not int
                or not 1 <= threshold <= 99):
            return outcome(1, "提醒門檻必須是 1 到 99 的整數", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            from . import handoff_reminder

            self._ensure_configured()
            self._discard_previews()
            state = handoff_reminder.configure(enabled, threshold)
            message = (f"已啟用 Claude Code 交接提醒，門檻 {state['threshold']}%。"
                       if state["enabled"] else "已停用 Claude Code 交接提醒。")
            return {**outcome(output=message), "handoff_reminder": state}
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def set_remember_host(self, host, enabled):
        """Install or remove remember's capture on Codex or Antigravity."""
        from . import remember_hosts

        if host not in remember_hosts.HOSTS or not isinstance(enabled, bool):
            return outcome(1, "host 必須是 codex 或 agy", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            self._ensure_configured()
            self._discard_previews()
            lines = (remember_hosts.install(host) if enabled
                     else remember_hosts.remove(host))
            message = "\n".join(lines) or "沒有需要改的"
            return {**outcome(output=message), "remember_hosts": _remember_hosts_state()}
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def set_autopush(self, wanted):
        """Schedule or unschedule the daily memory save."""
        if not isinstance(wanted, bool):
            return outcome(1, "參數不正確", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            from . import autopush

            self._ensure_configured()
            lines = autopush.enable() if wanted else autopush.disable()
            return {**outcome(), "output": "\n".join(lines)}
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def set_keepalive(self, wanted, times=None, tool=None):
        """Schedule or unschedule the calls that anchor the usage window."""
        if not isinstance(wanted, bool):
            return outcome(1, "參數不正確", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            from . import (
                keepalive_scheduler,
                keepalive_settings,
            )

            which = tool if isinstance(tool, str) and tool else keepalive_settings.DEFAULT_TOOL
            if not wanted:
                code, lines = keepalive_scheduler.disable(which)
            else:
                chosen = tuple(times) if isinstance(times, list) else ()
                code, lines = keepalive_scheduler.enable(chosen, tool=which)
            message = "\n".join(lines)
            if code != 0:
                return {**outcome(code, message, "KEEPALIVE_REFUSED"),
                        "output": message}
            return {**outcome(), "output": message}
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def set_autoupdate(self, wanted):
        """Turn the nightly tool update on or off; its time is the autopush slot."""
        if not isinstance(wanted, bool):
            return outcome(1, "參數不正確", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            from . import autoupdate

            lines = autoupdate.enable() if wanted else autoupdate.disable()
            return {**outcome(), "output": "\n".join(lines)}
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def set_restart_sessions(self, wanted):
        """After the nightly update, reopen AI sessions still on the old version (agents restart --stale)."""
        if not isinstance(wanted, bool):
            return outcome(1, "參數不正確", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            from . import autoupdate

            autoupdate.set_restart_sessions(wanted)
            message = "更新後會重開還在跑舊版的 session" if wanted else "更新後不再重開 session"
            return {**outcome(), "output": message}
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def set_reload_plugins(self, wanted):
        """After an acg plugin version update, refresh idle herdr panes (agents reload-plugins)."""
        if not isinstance(wanted, bool):
            return outcome(1, "參數不正確", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            from . import autoupdate

            autoupdate.set_reload_plugins(wanted)
            message = (
                "plugin 更新後會自動重新載入閒置的 agent 窗格"
                if wanted else "plugin 更新後不再自動重新載入窗格"
            )
            return {**outcome(), "output": message}
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def set_remote_control(self, wanted):
        """`agents rc enable|disable`: herdr's Claude panes open Remote Control by themselves."""
        if not isinstance(wanted, bool):
            return outcome(1, "參數不正確", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            from . import rc_autostart

            rc_autostart.set_enabled(wanted)
            if not wanted:
                return {**outcome(), "output": "不再自動開啟 herdr 裡 Claude 的 Remote Control"}
            lines = ["herdr 裡的 Claude 會自動開啟 Remote Control,重開窗格時也會帶 --rc"]
            if not _remote_control_state()["hook"]:
                lines.append("這台還沒裝 Claude 的 SessionStart hook(啟用記憶就會裝),新開的窗格暫時不會自動開")
            lines.append("要同步到其他機器,記得上傳 claude 設定")
            return {**outcome(), "output": "\n".join(lines)}
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def set_autopush_slot(self, clock):
        """Move this machine to a chosen time and rebuild its schedule."""
        if not isinstance(clock, str) or ":" not in clock:
            return outcome(1, "時間格式要像 04:30", "INVALID_ARGUMENT")
        hour, _, minute = clock.partition(":")
        try:
            hour, minute = int(hour), int(minute)
        except ValueError:
            return outcome(1, "時間格式要像 04:30", "INVALID_ARGUMENT")
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return outcome(1, "時間要在 00:00 到 23:59 之間", "INVALID_ARGUMENT")
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            from . import autopush, schedule_table

            self._ensure_configured()
            schedule_table.record(
                schedule_table.host_name(), schedule_table.Slot(hour, minute)
            )
            # 只搬時段,不動開關:自動上傳關著、只開自動更新時也能改時間
            lines = autopush.install(hour)
            return {**outcome(), "output": "\n".join(lines)}
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def open_memory_location(self, token):
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        try:
            if not isinstance(token, str) or token not in self._locations:
                raise ValueError("無效的記憶位置")
            location, repo, project_token = self._locations[token]
            if str(paths.SCRIPT_DIR) != repo:
                raise StalePreview("資料庫已切換，請重新整理")
            if project_token is not None:
                self._project_path(project_token)
            memory_paths.assert_plain_path(location, directory=True)
            if not location.is_dir():
                raise FileNotFoundError(f"尚未建立資料夾：{location}")
            command = "explorer" if sys.platform == "win32" else "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([command, str(location)], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return outcome(output=f"已開啟 {location}")
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            self._lock.release()

    def _preview(self, kind, tool: str = "", category: str = "", action: str = "",
                 project_token=None, include_herdr: bool | None = None):
        empty = {"token": "", "needs_confirmation": False, "scope": {}, "changes": [], "warnings": []}
        if not self._lock.acquire(blocking=False):
            return {**empty, **outcome(1, "另一個動作正在執行", "BUSY")}
        try:
            self._discard_previews()
            if paths.CONFIG_ERROR or not (paths.SCRIPT_DIR / "claude").is_dir():
                return {**empty, **outcome(1, "請先設定資料庫", "NOT_CONFIGURED")}
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
                if kind == "apply":
                    from .applyplan import plan

                    if tool != "all" and tool not in paths.ALL_TOOLS:
                        raise ValueError("無效的工具")
                    if include_herdr is None:
                        include_herdr = tool == "all" and category in ("all", "herdr")
                    if not isinstance(include_herdr, bool) or (
                        tool != "all" and (include_herdr or category == "herdr")
                    ) or (category == "herdr" and not include_herdr):
                        raise ValueError("無效的 Herdr 套用範圍")
                    tools = [] if category == "herdr" else (
                        list(paths.ALL_TOOLS) if tool == "all" else [tool]
                    )
                    candidate = plan(tools, category, include_herdr=include_herdr)
                    scope = {"tool": tool, "category": category}
                    identity = candidate.identity
                else:
                    from .memory_plan import plan

                    if action in ("adopt", "release"):
                        project = self._project_path(project_token)
                    else:
                        if project_token is not None:
                            raise ValueError("此操作不接受專案參數")
                        project = None
                    candidate = plan(action, project)
                    scope = {
                        "action": action,
                        "project_key": memory_paths.project_key(project).key if project else None,
                    }
                    identity = review.fingerprint(candidate.relevant_paths,
                                                  [candidate.relevant_values, review.git_state(paths.SCRIPT_DIR)])
            if not candidate.changes:
                if isinstance(candidate, ApplyPlan):
                    candidate.close()
                return {**empty, **outcome(output="\n".join(candidate.warnings) or "已一致"),
                        "scope": scope, "warnings": candidate.warnings}
            token = secrets.token_urlsafe(24)
            self._pending = {"kind": kind, "token": token, "plan": candidate,
                             "identity": identity, "project_token": project_token,
                             "repo": str(paths.SCRIPT_DIR)}
            output = "\n".join(f"{change['operation']} {change['destination']} — {change['reason']}"
                               for change in candidate.changes)
            output += "\n" + "\n".join(candidate.warnings)
            return {**empty, **outcome(output=output), "token": token, "needs_confirmation": True,
                    "scope": scope, "changes": candidate.changes, "warnings": candidate.warnings,
                    "consent": candidate.consent if isinstance(candidate, ApplyPlan) else []}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            return {**empty, **failure(exc)}
        finally:
            self._lock.release()

    def preview_apply(self, tool, category, include_herdr=None):
        return self._preview("apply", tool=tool, category=category, include_herdr=include_herdr)

    def preview_memory(self, action, project_token=None):
        return self._preview("memory", action=action, project_token=project_token)

    def _confirm(self, kind, token):
        if not self._lock.acquire(blocking=False):
            return outcome(1, "另一個動作正在執行", "BUSY")
        pending = None
        try:
            expected = self._pending
            if (not isinstance(token, str) or not expected or expected["kind"] != kind
                    or not secrets.compare_digest(token, expected["token"])):
                raise StalePreview("預覽已失效，請重新預覽")
            pending = expected
            self._pending = None
            if str(paths.SCRIPT_DIR) != pending["repo"]:
                raise StalePreview("資料庫已切換，請重新預覽")
            if pending["project_token"] is not None:
                self._project_path(pending["project_token"])
            candidate = pending["plan"]
            with apply_lock(timeout=0):
                if kind == "apply":
                    from .applyplan import execute

                    backup = execute(candidate)
                    buffer = io.StringIO()
                    if candidate.category in ("all", "settings"):
                        # Codex 與 Antigravity 的 hooks.json 不在預覽的檔案清單裡,跟 CLI 的 apply 一樣另外投影
                        from . import shared_hooks

                        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
                            shared_hooks.project_tools(candidate.tools)
                    if candidate.category == "all":
                        # 跟 CLI 的 apply 一樣:記下這台現在對齊資料庫的哪個 commit
                        from . import applied_state

                        applied_state.record(candidate.tools, applied=True)
                    if not candidate.herdr_change:
                        return outcome(output=buffer.getvalue() or "套用完成", backup=backup)
                    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
                        try:
                            ok = herdr.finish(candidate.herdr_change)
                        except (OSError, RuntimeError, ValueError) as exc:
                            return outcome(1, str(exc), "IO_ERROR", backup=backup)
                    if ok:
                        from . import applied_state

                        applied_state.record(["herdr"])
                    return outcome(
                        0 if ok else 1, buffer.getvalue() or "套用完成",
                        None if ok else "IO_ERROR", backup=backup,
                    )
                from .commands.memory_lifecycle import execute
                from .memory_plan import plan

                fresh = plan(candidate.action, candidate.project)
                identity = review.fingerprint(fresh.relevant_paths,
                                              [fresh.relevant_values, review.git_state(paths.SCRIPT_DIR)])
                if identity != pending["identity"] or fresh.changes != candidate.changes:
                    raise StalePreview("內容在預覽後已有變動，請重新預覽")
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
                    result = execute(candidate.action, candidate.project, lock_held=True)
                return outcome(result.code, buffer.getvalue(), backup=result.backup_path,
                               recovery=result.recovery_required)
        except TimeoutError as exc:
            # Acquiring the backend lock did not start a mutation.
            if pending:
                self._pending = pending
                pending = None
            return failure(exc)
        except (OSError, RuntimeError, ValueError) as exc:
            return failure(exc)
        finally:
            if pending and pending["kind"] == "apply":
                pending["plan"].close()
            self._lock.release()

    def confirm_apply(self, token):
        return self._confirm("apply", token)

    def confirm_memory(self, token):
        return self._confirm("memory", token)
