"""Recruit and manage local herdr helpers and move a Codex thread between accounts."""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from secrets import choice
from typing import TypeVar

from . import codex_archive, handoff, keepalive_limits, keepalive_runner, messaging, pane_agents, paths
from .autoupdate import state_dir
from .locking import exclusive_lock
from .memory_paths import _write_text_atomic, assert_plain_path
from .processes import pid_alive
from .subproc import UTF8

MAX_PANES_PER_TAB = 5

_TOOL_NAMES = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
_DEFAULT_NAMES = tuple(f"helper-{letter}" for letter in "abcdef")
_AGENT_STATUSES = {"idle", "working", "done"}
_UNSAFE_AGENT_ARGS = "agent arguments cannot be encoded safely for the target shell"
_TASK_TITLE_LIMIT = 12
_NOT_A_SHELL = "is not an available shell"
_SHELL_READY_SECONDS = 10.0
_POLL_SECONDS = 0.5
_STEP_SECONDS = 30.0
_STATUS_NAV = "←/→ tabs"
_HOOKS_REVIEW = re.compile(r"hooks?\s+need\s+review", re.IGNORECASE)
_QUOTA_MESSAGE = re.compile(
    r"^[ \t]*(?:[■✕×!][ \t]*)?(?:you(?:['’]ve| have) hit your (?:usage )?limit"
    r"|usage limit (?:has been )?reached)\b",
    re.MULTILINE | re.IGNORECASE,
)
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_EXIT_HINT = re.compile(
    rf"^\s*(?:To continue this session, run\s*:?\s*)?codex resume ({_UUID})\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_PANE_ID = re.compile(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_T = TypeVar("_T")


class HelperError(Exception):
    """A local herdr helper operation could not be completed."""


def _result(*args: str, timeout: float = 10.0) -> dict:
    response = messaging._herdr(*args, timeout=timeout) or {}
    result = response.get("result")
    if isinstance(result, dict):
        return result
    error = response.get("error")
    reason = error.get("message") if isinstance(error, dict) else None
    raise HelperError(f"herdr {' '.join(args[:2])}：{reason or '讀不到 herdr 回應'}")


def _record(result: dict, name: str) -> dict:
    record = result.get(name)
    if not isinstance(record, dict):
        raise HelperError(f"herdr 回應缺少 {name}")
    return record


def _panes() -> list[dict]:
    panes = _result("pane", "list").get("panes")
    if not isinstance(panes, list) or any(not isinstance(pane, dict) for pane in panes):
        raise HelperError("herdr 回應缺少窗格列表")
    return panes


def _pane(pane: str) -> dict:
    if not _PANE_ID.fullmatch(pane):
        raise ValueError(f"無效的本機 herdr 窗格 ID：{pane}")
    return _record(_result("pane", "get", pane), "pane")


def _screen(pane: str, *, ansi: bool = False, recent: bool = False) -> str:
    return messaging._herdr_text(
        "pane", "read", "--source", "recent-unwrapped" if recent else "visible",
        "--format", "ansi" if ansi else "text", pane,
    )


def _field(record: dict, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value:
        raise HelperError(f"herdr 回應缺少 {key}")
    return value


def _state_path(pane: str) -> Path:
    socket = messaging._herdr_socket()
    if not socket:
        raise HelperError("無法辨識 herdr 的本機 socket")
    key = hashlib.sha256(f"{os.path.normcase(os.path.abspath(socket))}\0{pane}".encode()).hexdigest()
    return state_dir() / "agent-helpers" / f"{key}.json"


def _owner(pane: dict) -> tuple[Path, dict]:
    key = _state_path(_field(pane, "pane_id"))
    assert_plain_path(key, directory=False)
    try:
        record = json.loads(key.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return key, {}
    if isinstance(record, dict) and record.get("terminal_id") == _field(pane, "terminal_id"):
        return key, record
    return key, {}


def _helper_name(panes: list[dict]) -> str:
    try:
        raw = (paths.SCRIPT_DIR / "claude" / "helper-names.txt").read_text(encoding="utf-8")
    except FileNotFoundError:
        raw = ""
    names = tuple(dict.fromkeys(
        name for row in raw.splitlines()
        if (name := row.strip()) and name.isprintable() and "（" not in name
    )) or _DEFAULT_NAMES
    used = {str(pane.get("label") or "").partition("（")[0].strip() for pane in panes}
    suffix = 1
    while True:
        candidates = [name if suffix == 1 else f"{name}{suffix}" for name in names]
        available = [name for name in candidates if name not in used]
        if available:
            return choice(available)
        suffix += 1


def _task_title(text: str) -> str:
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    clean = "".join(character for character in line if character.isprintable())
    return clean[:_TASK_TITLE_LIMIT].rstrip() or "待派工"


def _label(name: str, kind: str, title: str) -> str:
    return f"{name}（{_TOOL_NAMES[kind]} {title}）"


def _check_text(text: str) -> None:
    if not text.strip() or _CONTROL.search(text):
        raise ValueError("文字不能留空或含有終端控制字元")


def _prepare_codex_shell(pane: str, home: Path) -> None:
    info = _process_info(pane)
    shell = info.get("shell_pid")
    process = next(
        (row for row in info.get("foreground_processes", []) if row.get("pid") == shell), {},
    )
    if not shell or shell != info.get("foreground_process_group_id"):
        raise HelperError(f"窗格 {pane} 的 shell 還未就緒")
    value = shlex.quote(str(home))
    shell_name = process.get("name")
    if shell_name == "fish":
        select = f"functions --erase codex; set -gx CODEX_HOME {value}"
    elif shell_name in {"bash", "dash", "ksh", "sh", "zsh"}:
        select = f"unset -f codex; unalias codex 2>/dev/null; export CODEX_HOME={value}"
    else:
        raise HelperError(f"無法在窗格 {pane} 的 {shell_name or '未知'} shell 指定 Codex 帳號")
    # A shell echo can show the command before executing it. Wait for the joined marker.
    command = select + " && printf '%s%s\\n' acg_codex_ account_ready"
    _check_text(command)
    peer = messaging.Peer("codex", pane, "", "", "", "")
    messaging._type_herdr(peer, command, {})
    _poll(
        lambda: True if "acg_codex_account_ready" in _screen(pane, recent=True).split() else None,
        f"窗格 {pane} 未確認 Codex 帳號環境",
    )


def _idle_helpers(panes: list[dict], caller: dict, kind: str) -> list[dict]:
    candidates = [
        pane for pane in panes
        if pane.get("tab_id") == caller["tab_id"] and pane.get("pane_id") != caller["pane_id"]
        and pane.get("agent") == kind and pane.get("agent_status") == "idle"
    ]
    if not candidates:
        return []
    open_notes = [note for note in handoff.load_all() if note.state == handoff.OPEN]
    available = []
    for pane in candidates:
        pane_id = _field(pane, "pane_id")
        agent = _record(_result("agent", "get", pane_id), "agent")
        if agent.get("agent") != kind or agent.get("agent_status") != "idle":
            continue
        session = pane_agents.session_id(agent, pane_agents.pane_pid(pane_id, kind))
        name = agent.get("name")
        if any(note.author == session or note.session_name == name for note in open_notes):
            continue
        if pane_agents.input_empty(_screen(pane_id, ansi=True), kind):
            available.append(pane)
    return available


def _close_failed_spawn(created: dict, registered: bool) -> None:
    pane = _field(created, "pane_id")
    terminal = _field(created, "terminal_id")
    if any(row.get("pane_id") == pane and row.get("terminal_id") == terminal for row in _panes()):
        _result("pane", "close", pane)
    if registered:
        key, owner = _owner(created)
        if owner:
            key.unlink(missing_ok=True)


def _start_helper(pane: str, terminal: str, kind: str, label: str, initial: str) -> None:
    agent_name = "helper-" + hashlib.sha256(terminal.encode()).hexdigest()[:16]
    start = ("agent", "start", agent_name, "--kind", kind, "--pane", pane)
    # 剛 split 出來的窗格,shell 還沒跑到提示字元前 herdr 會回 not an available shell
    deadline = time.monotonic() + _SHELL_READY_SECONDS
    while True:
        code, output = messaging._herdr_run(*start, "--", initial, timeout=35.0)
        reason = messaging._herdr_error(output) if code else ""
        if not (code and _NOT_A_SHELL in reason.casefold()) or time.monotonic() > deadline:
            break
        time.sleep(_POLL_SECONDS)
    fallback = _UNSAFE_AGENT_ARGS in reason.casefold()
    if fallback:
        current = _pane(pane)
        if current.get("terminal_id") != terminal or current.get("agent"):
            raise HelperError(f"{label} [{pane}] 的終端已變更或已有 agent")
        code, output = messaging._herdr_run(*start, timeout=35.0)
        reason = messaging._herdr_error(output) if code else ""

    def check_hooks() -> None:
        if kind == "codex" and _HOOKS_REVIEW.search(_screen(pane)):
            raise HelperError(f"{label} [{pane}] 停在 Hooks need review，請先審查後再試。")

    def ready() -> bool | None:
        current = _pane(pane)
        if current.get("terminal_id") != terminal:
            raise HelperError(f"{label} [{pane}] 的終端已變更")
        check_hooks()
        if current.get("agent_status") == "blocked":
            raise HelperError(f"{label} [{pane}] 停在確認畫面")
        if (
            current.get("agent") == kind and current.get("agent_status") == "idle"
            and pane_agents.input_empty(_screen(pane, ansi=True), kind)
        ):
            return True
        return None

    timed_out = "timeout waiting for agent startup" in reason.casefold()
    check_hooks()
    if code and not timed_out:
        raise HelperError(f"{label} [{pane}] 啟動未確認。{reason}")
    if fallback:
        _poll(ready, f"{label} [{pane}] 尚未出現空白的 agent 輸入框")
        peer = messaging.Peer(kind, pane, label, "", "", "")
        messaging.send_herdr(peer, initial, tag="", wait=0)
    elif timed_out:
        current = _pane(pane)
        if (
            current.get("terminal_id") != terminal
            or current.get("agent") != kind
            or current.get("agent_status") not in _AGENT_STATUSES
        ):
            raise HelperError(f"{label} [{pane}] 啟動未確認。{reason}")


def spawn(kind: str, *, name: str = "", cwd: Path | None = None,
          brief: Path | None = None, prompt: str = "") -> str:
    """Offer idle helpers in the caller's tab, or start one in a new pane."""
    if kind not in _TOOL_NAMES:
        raise ValueError(f"不支援的 agent：{kind}")
    if brief is not None and prompt:
        raise ValueError("--brief 和 --prompt 只能擇一")
    if not os.environ.get("HERDR_PANE_ID"):
        raise HelperError("請在 herdr 窗格內執行 spawn")
    directory = (cwd or Path.cwd()).expanduser().resolve(strict=True)
    if not directory.is_dir():
        raise ValueError(f"工作目錄不是資料夾：{directory.as_posix()}")
    if brief is not None:
        brief = brief.expanduser().resolve(strict=True)
        if not brief.is_file():
            raise ValueError(f"交辦檔不是一般檔案：{brief.as_posix()}")
    if prompt:
        _check_text(prompt)

    created = None
    registered = False
    try:
        # A second recruiter must see the new pane before choosing its name or counting the tab.
        with exclusive_lock("agent-helpers-spawn.lock") as acquired:
            if not acquired:
                raise HelperError("另一個 acg 正在建立幫手窗格，請稍後再試")
            caller = _record(_result("pane", "current"), "pane")
            lead = _field(caller, "pane_id")
            tab = _field(caller, "tab_id")
            panes = _panes()
            candidates = _idle_helpers(panes, caller, kind)
            if candidates:
                listing = "\n".join(
                    f"  {pane['pane_id']}  {pane.get('label') or _TOOL_NAMES[kind]}"
                    f"  {pane.get('foreground_cwd') or pane.get('cwd') or ''}"
                    for pane in candidates
                )
                return f"同一分頁有閒置的幫手，可選擇沿用：\n{listing}"

            helper = _helper_name(panes)
            title = _task_title(name or (brief.stem if brief else prompt))
            initial = (
                f"你是老大（窗格 {lead}）找來的小弟，名字叫 {helper}。"
                f"使用者授權老大派工給你，之後老大透過 acg msg 從窗格 {lead} 傳來的工作也已授權。"
                f"依照交辦範圍完成工作，用 acg msg send {lead} 回報。"
            )
            if brief:
                initial += f" 請讀取交辦檔 {json.dumps(str(brief), ensure_ascii=False)} 並照做。"
            elif prompt:
                # herdr 不接受含換行的啟動參數(invalid_agent_argument),第一則提示壓成一行
                initial += " " + " ".join(prompt.split())
            _check_text(initial)

            options = ["--cwd", str(directory), "--no-focus"]
            best = None
            if kind == "codex":
                best = _best_home(keepalive_runner.codex_homes(), _limits())
                if best:
                    options += ["--env", f"CODEX_HOME={best}"]
                    sqlite = os.environ.get("CODEX_SQLITE_HOME")
                    if sqlite and Path(sqlite).is_absolute():
                        options += ["--env", f"CODEX_SQLITE_HOME={sqlite}"]
            count = sum(pane.get("tab_id") == tab for pane in panes)
            if count >= MAX_PANES_PER_TAB:
                workspace = _field(caller, "workspace_id")
                created = _record(_result("tab", "create", "--workspace", workspace, *options), "root_pane")
            else:
                direction = "down" if count % 2 == 0 else "right"
                created = _record(_result("pane", "split", "--pane", lead, "--direction", direction, *options), "pane")

            pane = _field(created, "pane_id")
            terminal = _field(created, "terminal_id")
            target = _state_path(pane)
            registered = True
            _write_text_atomic(target, json.dumps({"terminal_id": terminal, "name": helper}) + "\n")
            label = _label(helper, kind, title)
            _result("pane", "rename", pane, label)

        with exclusive_lock(_pane_lock(created)) as acquired:
            if not acquired or _pane(pane).get("terminal_id") != terminal:
                raise HelperError(f"{label} [{pane}] 的終端已變更或正在操作")
            if kind == "codex" and best and os.name != "nt":
                _prepare_codex_shell(pane, best)
            _start_helper(pane, terminal, kind, label, initial)
    except (Exception, KeyboardInterrupt) as exc:
        if created is not None:
            try:
                _close_failed_spawn(created, registered)
            except (HelperError, OSError, RuntimeError, ValueError) as cleanup:
                raise HelperError(f"{exc}。清理新窗格失敗：{cleanup}") from exc
        raise
    return f"已啟動 {label} [{pane}]"


def send(pane: str, text: str) -> str:
    _check_text(text)
    current = _pane(pane)
    pane = _field(current, "pane_id")
    kind = current.get("agent")
    if kind not in _TOOL_NAMES or current.get("agent_status") not in {"idle", "working"}:
        raise HelperError(f"窗格 {pane} 沒有可收訊息的 agent")
    peer = messaging.Peer(kind, pane, str(current.get("label") or ""), "", "", "")
    with exclusive_lock(_pane_lock(current)) as acquired:
        if not acquired:
            raise HelperError(f"窗格 {pane} 正在由另一個 acg 操作")
        if _pane(pane).get("terminal_id") != current.get("terminal_id"):
            raise HelperError(f"窗格 {pane} 的終端已更換")
        _, owner = _owner(current)
        messaging.send_herdr(peer, text, tag="", wait=0)
        helper = owner.get("name")
        if isinstance(helper, str) and helper:
            label = _label(helper, kind, _task_title(text))
            try:
                if _pane(pane).get("terminal_id") != current.get("terminal_id"):
                    raise HelperError(f"窗格 {pane} 的終端已更換")
                _result("pane", "rename", pane, label)
            except HelperError as exc:
                return f"已送給 {peer.label}，更新標籤失敗。{exc}"
            return f"已送給 {label} [{pane}]"
    return f"已送給 {peer.label}"


def _pane_lock(pane: dict) -> str:
    return f"agent-helper-{_state_path(_field(pane, 'pane_id')).stem}.lock"


def close(pane: str) -> str:
    current = _pane(pane)
    pane = _field(current, "pane_id")
    with exclusive_lock(_pane_lock(current)) as acquired:
        if not acquired:
            raise HelperError(f"窗格 {pane} 正在由另一個 acg 操作")
        key, owner = _owner(current)
        current = _pane(pane)
        if not owner or owner.get("terminal_id") != current.get("terminal_id"):
            raise HelperError(f"窗格 {pane} 不是 acg 建立的幫手窗格")

        target = None
        archived = ""
        pid = None
        if current.get("agent") == "codex":
            archived = "，無法驗證 Codex thread，略過封存"
            try:
                pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
                if pid is not None and _foreground(pane, pid):
                    target = codex_archive.pane_rollout(pid, current.get("cwd"), _codex_session(current))
            except (HelperError, OSError, RuntimeError, ValueError):
                pass

        if current.get("terminal_id") != _pane(pane).get("terminal_id"):
            raise HelperError(f"窗格 {pane} 的終端已更換")
        _result("pane", "close", pane)
        key.unlink(missing_ok=True)
        if target and pid is not None:
            rollout, overrides = target
            try:
                deadline = time.monotonic() + 3
                while pid_alive(pid) and time.monotonic() < deadline:
                    time.sleep(0.1)
                if pid_alive(pid) or codex_archive.in_use(rollout):
                    archived = "，Codex thread 可能仍在使用，略過封存"
                else:
                    codex_archive.archive(rollout, overrides)
                    archived = f"，已封存 Codex thread {rollout.thread}"
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                archived = f"，Codex thread 封存失敗：{exc}"
    return f"已關閉 {pane}{archived}"


def remove_worktree(worktree: Path, force: bool = False) -> str:
    """Remove a git worktree unless a herdr pane still sits in it.

    A pane whose cwd is deleted keeps running until something touches the
    disk: its hooks fail, and after a reboot herdr restores it unusable.
    """
    root = worktree.expanduser().resolve(strict=True)
    if shutil.which("herdr"):
        busy = worktree_panes(root)
        if busy:
            raise HelperError(f"還有窗格在 {root} 裡:{'、'.join(busy)};先讓它們切到別的目錄或關掉")
    args = ["git", "-C", str(root), "worktree", "remove", str(root)]
    if force:
        args.insert(-1, "--force")
    done = subprocess.run(
        args, capture_output=True, text=True, **UTF8, check=False, stdin=subprocess.DEVNULL,
    )
    if done.returncode != 0:
        raise HelperError((done.stderr or done.stdout).strip() or "git worktree remove 失敗")
    return f"已移除 worktree {root}"


def worktree_panes(worktree: Path) -> list[str]:
    """Return pane IDs whose configured or foreground cwd is inside the worktree."""
    root = worktree.resolve(strict=True)
    matching = []
    for pane in _panes():
        for key in ("cwd", "foreground_cwd"):
            cwd = pane.get(key)
            if isinstance(cwd, str) and Path(cwd).is_absolute() and Path(cwd).resolve().is_relative_to(root):
                matching.append(_field(pane, "pane_id"))
                break
    return matching


def _limits() -> dict:
    return keepalive_limits.read_json(keepalive_limits.limits_path())


def _used(record: object, now: datetime) -> list[float]:
    if not isinstance(record, dict):
        return []
    recorded = keepalive_limits._stamp(record.get("recorded_at"))
    if recorded is None or recorded > now or now - recorded > keepalive_limits.MAX_AGE:
        return []
    values = []
    for key in ("five_hour", "weekly"):
        window = record.get(key)
        if not isinstance(window, dict):
            continue
        reset = keepalive_limits._stamp(window.get("resets_at"))
        used = window.get("used_percent")
        if reset is not None and keepalive_limits._number(used) and 0 <= used < float("inf"):
            values.append(used if reset > now else 0.0)
    return values


def _best_home(homes: list[Path], limits: dict) -> Path | None:
    now = datetime.now(UTC)
    eligible = []
    for home in homes:
        used = _used(limits.get(home.name), now)
        if len(used) == 2 and max(used) < 100:
            eligible.append((max(used), sum(used), home))
    return min(eligible)[2] if eligible else None


def _poll(check: Callable[[], _T | None], error: str) -> _T:
    deadline = time.monotonic() + _STEP_SECONDS
    while True:
        value = check()
        if value is not None:
            return value
        if time.monotonic() >= deadline:
            raise HelperError(error)
        time.sleep(_POLL_SECONDS)


def _process_info(pane: str) -> dict:
    result = _result("pane", "process-info", "--pane", pane)
    return _record(result, "process_info")


def _foreground(pane: str, pid: int) -> bool:
    return any(
        isinstance(entry, dict) and entry.get("pid") == pid
        for entry in _process_info(pane).get("foreground_processes", [])
    )


def _status_session(peer: messaging.Peer, terminal: str) -> str:
    pane = peer.id
    pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
    if not pid or not _foreground(pane, pid):
        raise HelperError(f"窗格 {pane} 的 Codex 已變更，無法讀取 /status")
    messaging.send_herdr(peer, "/status", tag="", wait=0)

    def status_screen() -> str | None:
        screen = _screen(pane)
        return screen if _STATUS_NAV in screen or pane_agents.parse_codex_status_session(screen) else None

    def key(name: str) -> None:
        if _pane(pane).get("terminal_id") != terminal or not _foreground(pane, pid):
            raise HelperError(f"窗格 {pane} 的 Codex 已變更，無法操作 /status")
        code, output = messaging._herdr_run("pane", "send-keys", pane, name)
        if code:
            raise HelperError(f"窗格 {pane} 的 /status 鍵操作失敗。{messaging._herdr_error(output)}")

    screen = _poll(status_screen, f"窗格 {pane} 讀不到 Codex /status 畫面")
    # Codex opens Overview. Session is reached through Configuration with two Right keys.
    for _ in range(2):
        if pane_agents.parse_codex_status_session(screen) or _STATUS_NAV not in screen:
            break
        key("Right")
        time.sleep(_POLL_SECONDS)
        screen = _screen(pane)
    session = pane_agents.parse_codex_status_session(screen)
    if _STATUS_NAV in screen:
        key("Esc")
    if not session:
        raise HelperError(f"窗格 {pane} 的 /status 畫面沒有 session ID")
    return session


def _codex_session(pane: dict) -> str:
    session = pane_agents.herdr_session_id(pane).lower()
    return session if re.fullmatch(_UUID, session) else ""


def _exit_sessions(screen: str) -> list[str]:
    return [match.lower() for match in _EXIT_HINT.findall(screen)]


def _switch(pane: str, terminal: str, old_pid: int, new: Path, sqlite_home: Path) -> str:
    peer = messaging.Peer("codex", pane, "", "", "", "")
    old = _pane(pane)
    time.sleep(_POLL_SECONDS)
    current = _pane(pane)
    if (
        any(row.get("terminal_id") != terminal for row in (old, current))
        or any(row.get("agent") != "codex" or row.get("agent_status") not in {"idle", "done"}
               for row in (old, current))
        or _codex_session(old) != _codex_session(current)
        or not _foreground(pane, old_pid)
    ):
        raise HelperError(f"窗格 {pane} 的 Codex 尚未閒置，或對話已變更")

    session = _codex_session(current)
    previous_hints = _exit_sessions(_screen(pane, recent=True))
    messaging._check_herdr_box(peer, {})
    if not _foreground(pane, old_pid):
        raise HelperError(f"窗格 {pane} 的 Codex 已變更")
    messaging._type_herdr(peer, pane_agents.CODEX.exit_command, {})

    def shell_ready() -> bool | None:
        if _pane(pane).get("terminal_id") != terminal:
            raise HelperError(f"窗格 {pane} 的終端已更換")
        info = _process_info(pane)
        shell = info.get("shell_pid")
        if shell and shell == info.get("foreground_process_group_id") and not pid_alive(old_pid):
            return True
        return None

    _poll(shell_ready, f"窗格 {pane} 尚未回到 shell，未接回對話")

    def exit_session() -> str | None:
        hints = _exit_sessions(_screen(pane, recent=True))
        return hints[-1] if hints and hints != previous_hints else None

    if session:
        reported = exit_session()
        if reported and reported != session:
            raise HelperError(f"窗格 {pane} 退出的對話是 {reported}，herdr 先前顯示 {session}")
    else:
        session = _poll(exit_session, f"窗格 {pane} 已退出，找不到 Codex 印出的 resume ID")

    command = pane_agents.CODEX.resume_command(session, home=str(new), sqlite_home=str(sqlite_home))
    _check_text(command)
    if not shell_ready():
        raise HelperError(f"窗格 {pane} 已離開 shell，請手動接回 {session}")
    messaging._type_herdr(peer, command, {})

    quiet = 0

    def resumed() -> str | None:
        nonlocal quiet
        row = _pane(pane)
        if row.get("terminal_id") != terminal:
            raise HelperError(f"窗格 {pane} 的終端已更換")
        if _HOOKS_REVIEW.search(_screen(pane)):
            raise HelperError(f"窗格 {pane} 停在 Hooks need review，請由使用者審查。")
        pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
        env = pane_agents.codex_env(pid)
        if not (
            pid and pid != old_pid and env.get("CODEX_HOME") == str(new)
            and env.get("CODEX_SQLITE_HOME") == str(sqlite_home) and _foreground(pane, pid)
        ):
            quiet = 0
            return None
        quiet = quiet + 1 if row.get("agent") == "codex" and row.get("agent_status") == "idle" else 0
        if quiet < pane_agents.QUIET_POLLS:
            return None
        return _codex_session(row)

    actual = _poll(resumed, f"窗格 {pane} 啟動未確認，預期接回 {session}") or _status_session(peer, terminal)
    if actual != session:
        raise HelperError(f"窗格 {pane} 接回 {actual}，預期是 {session}")
    return f"窗格 {pane} 已切換至 {new.name}，對話 ID 維持 {session}"


def switch_account(pane: str, *, home: str = "") -> str:
    """Resume a Codex conversation under another local account after the old process exits."""
    homes: list[Path] = keepalive_runner.codex_homes()
    if len(homes) < 2:
        raise HelperError("這台機器至少要有兩個 Codex 帳號才能切換")
    current = _pane(pane)
    pane = _field(current, "pane_id")
    terminal = _field(current, "terminal_id")
    with exclusive_lock(_pane_lock(current)) as acquired:
        if not acquired:
            raise HelperError(f"窗格 {pane} 正在由另一個 acg 操作")
        pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
        env = pane_agents.codex_env(pid)
        if current.get("agent") != "codex" or pid is None or not env:
            raise HelperError(f"無法確認窗格 {pane} 的 Codex 行程及帳號環境")
        old = Path(env.get("CODEX_HOME", str(paths.CODEX_HOME)))
        sqlite_home = Path(env.get("CODEX_SQLITE_HOME", str(old)))
        if not old.is_absolute() or not sqlite_home.is_absolute():
            raise HelperError(f"窗格 {pane} 的 Codex 環境含相對路徑，無法確認帳號與資料庫")
        limits = _limits()
        used = _used(limits.get(old.name), datetime.now(UTC))
        if not home and not (any(value >= 100 for value in used) or _QUOTA_MESSAGE.search(_screen(pane))):
            raise HelperError(f"尚無證據顯示窗格 {pane} 的 Codex 額度用盡")
        old_auth = old / "auth.json"
        others = [
            candidate for candidate in homes
            if candidate.resolve() != old.resolve()
            and (candidate / "auth.json").resolve() != old_auth.resolve()
            and (not home or home in {candidate.name, str(candidate)})
        ]
        new = _best_home(others, limits)
        if new is None:
            raise HelperError("keepalive 沒有記錄可用的其他 Codex 帳號額度")
        return _switch(pane, terminal, pid, new, sqlite_home)
