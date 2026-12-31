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

from . import (
    agy_accounts,
    codex_archive,
    codex_hook_trust,
    handoff,
    keepalive_limits,
    keepalive_runner,
    pane_agents,
    pane_driver,
    paths,
)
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
_HOOKS_REVIEW = re.compile(r"hooks?\s+need\s+review", re.IGNORECASE)
_QUOTA_MESSAGE = re.compile(
    r"^[ \t]*(?:[■✕×!][ \t]*)?(?:you(?:['’]ve| have) hit your (?:usage )?limit"
    r"|usage limit (?:has been )?reached)\b",
    re.MULTILINE | re.IGNORECASE,
)
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_PANE_ID = re.compile(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_T = TypeVar("_T")


# 幫手操作與 pane_driver 共用一種錯誤:窗格層的拒絕和這裡的拒絕由同一個 except 接住
HelperError = pane_driver.PaneError


def _result(*args: str, timeout: float = 10.0) -> dict:
    return pane_driver.result(*args, timeout=timeout)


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
    return pane_driver.text(
        "pane", "read", "--source", "recent-unwrapped" if recent else "visible",
        "--format", "ansi" if ansi else "text", pane,
    )


def _field(record: dict, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value:
        raise HelperError(f"herdr 回應缺少 {key}")
    return value


def _state_path(pane: str) -> Path:
    socket = pane_driver.socket()
    if not socket:
        raise HelperError("無法辨識 herdr 的本機 socket")
    key = hashlib.sha256(f"{os.path.normcase(os.path.abspath(socket))}\0{pane}".encode()).hexdigest()
    return state_dir() / "agent-helpers" / f"{key}.json"


def _managed_agent_name(terminal: str) -> str:
    return "helper-" + hashlib.sha256(terminal.encode()).hexdigest()[:16]


def _pane_agent_name(pane: dict) -> str:
    direct = pane.get("name")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    if not pane.get("agent"):
        return ""
    pane_id = pane.get("pane_id")
    if not isinstance(pane_id, str) or not pane_id:
        return ""
    try:
        agent = pane_driver.agent(pane_id)
    except pane_driver.PaneError:
        return ""
    name = (agent or {}).get("name")
    return name.strip() if isinstance(name, str) and name.strip() else ""


def _owner(pane: dict) -> tuple[Path, dict]:
    key = _state_path(_field(pane, "pane_id"))
    assert_plain_path(key, directory=False)
    try:
        record = json.loads(key.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return key, {}
    if not isinstance(record, dict):
        return key, {}
    recorded_terminal = record.get("terminal_id")
    if recorded_terminal == _field(pane, "terminal_id"):
        return key, record
    # herdr 重開恢復後 terminal_id 可能換新,但幫手專屬的 agent 名稱 helper-<hash> 會保留
    if isinstance(recorded_terminal, str) and recorded_terminal:
        expected = record.get("agent_name")
        # 收進來的窗格可能本來就有使用者取的名稱,照它認
        known = isinstance(expected, str) and expected and (expected.startswith("helper-") or record.get("adopted"))
        if not known:
            expected = _managed_agent_name(recorded_terminal)
        if _pane_agent_name(pane) == expected:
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


def _codex_wrapper(shell_name: str, home: Path) -> str:
    """Shell code giving the next `codex` in this shell `home`, one time only.

    herdr types a bare `codex`, so a user's account-picking function would override
    CODEX_HOME. The wrapper puts that function (or alias) back before it runs:
    removing it for good left `codex <account>` silently broken in helper panes.
    """
    value = shlex.quote(str(home))
    if shell_name == "fish":
        return (
            "functions -q codex; and functions --copy codex _acg_codex; "
            "functions --erase codex; function codex; functions --erase codex; "
            "functions -q _acg_codex; and functions --copy _acg_codex codex; "
            "and functions --erase _acg_codex; "
            f"env CODEX_HOME={value} codex $argv; end"
        )
    launch = f'CODEX_HOME={value} command codex "$@"'
    if shell_name in {"bash", "zsh"}:
        # `function codex`:寫成 `codex()` 的話,使用者的 alias 會在解析這一行時就展開
        return (
            "_acg_codex=$(typeset -f codex); _acg_alias=$(alias codex 2>/dev/null); "
            "unalias codex 2>/dev/null; function codex { unset -f codex; "
            'eval "$_acg_codex"; '
            '[ -z "$_acg_alias" ] || eval "alias ${_acg_alias#alias }"; '
            f"unset _acg_codex _acg_alias; {launch}; }}"
        )
    if shell_name in {"dash", "ksh", "sh"}:
        # 這幾種 shell 讀不回函式內容,原本的函式留不住;macOS 的 ksh 在函式裡
        # unset 自己會當掉,有 alias 時一行定義函式也會壞,所以只拿掉再設變數
        return f"unset -f codex; unalias codex 2>/dev/null; export CODEX_HOME={value}"
    raise HelperError(f"無法在 {shell_name or '未知'} shell 指定 Codex 帳號")


def _prepare_codex_shell(pane: str, terminal: str, home: Path) -> None:
    info = pane_driver.process_info(pane)
    shell = info.get("shell_pid")
    process = next(
        (row for row in info.get("foreground_processes", []) if row.get("pid") == shell), {},
    )
    if not shell or shell != info.get("foreground_process_group_id"):
        raise HelperError(f"窗格 {pane} 的 shell 還未就緒")
    select = _codex_wrapper(process.get("name") or "", home)
    # A shell echo can show the command before executing it. Wait for the joined marker.
    command = select + " && printf '%s%s\\n' acg_codex_ account_ready"
    _check_text(command)
    pane_driver.type_into_shell(pane, command, None, terminal=terminal)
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
        pid = pane_agents.pane_pid(pane_id, kind)
        if pane_agents.pane_stale(kind, pid) is True:
            continue
        session = pane_agents.session_id(agent, pid)
        name = str(agent.get("name") or "").strip()
        if any(
            (session and note.author == session) or (name and note.session_name == name)
            for note in open_notes
        ):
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
            from . import helper_watch

            helper_watch.forget(key)


def _prompt_args(kind: str, initial: str) -> "tuple[str, ...]":
    """The first prompt as each agent takes it on its command line.

    agy 1.5.30 reads a prompt only from -p, -i or stdin: a bare argument is
    refused and agy exits, so every agy spawn timed out (2026-12-14).
    """
    return ("-i", initial) if kind == "agy" else (initial,)


def _launch_options(kind: str, model: str | None, effort: str | None) -> tuple[str, ...]:
    args = []
    for flag, value in (("--model", model), ("--effort", effort)):
        if value is None:
            continue
        if kind == "agy":
            raise ValueError(f"agy 不支援 {flag}")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value):
            raise ValueError(f"{flag} 的值無效，請以英數字開頭，只使用英數字、底線、點或連字號")
        if kind == "claude":
            args.extend((flag, value))
        elif flag == "--model":
            args.extend(("-m", value))
        else:
            args.extend(("-c", f"model_reasoning_effort={value}"))
    return tuple(args)


def _hooks_review(pane: str, home: Path | None = None) -> str:
    """Which account's hooks wait and whose they are; the pane is gone by the time anyone reads this."""
    if home is None:
        pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
        # 讀不到行程就不知道是哪個帳號:不要猜成預設的那個
        if not pid or not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
            return f"停在 Hooks need review，請先審查後再試。執行 {paths.ENTRYPOINT} hooks list 看是哪個帳號的哪些 hook"
        home = Path(pane_agents.codex_env(pid).get("CODEX_HOME") or str(paths.CODEX_HOME))
    waiting = codex_hook_trust.unapproved(home)
    which = f"待審：{'、'.join(waiting)}。" if waiting else ""
    return f"停在 Hooks need review（帳號 {home.name}）。{which}請由使用者在這個帳號的 Codex 用 /hooks 審查後再試"


def _start_helper(
    pane: str, terminal: str, kind: str, label: str, initial: str, *, command: str = "",
    options: tuple[str, ...] = (),
) -> None:
    """Start the agent and give it its first prompt; `command` names one account to start it as."""
    agent_name = _managed_agent_name(terminal)
    start = ("agent", "start", agent_name, "--kind", kind, "--pane", pane)
    # 剛 split 出來的窗格,shell 還沒跑到提示字元前 herdr 會回 not an available shell
    since = time.monotonic()
    deadline = since + _SHELL_READY_SECONDS
    git_bash = False
    code, reason = 1, _NOT_A_SHELL
    while True:
        # 指定 agy 帳號得自己打指令。Git Bash 被 herdr 拒絕後也只等 shell 閒下來。
        if not command and not git_bash:
            code, out, err = pane_driver.run(*start, "--", *options, *_prompt_args(kind, initial), timeout=35.0)
            reason = pane_driver.error_text(err or out) if code else ""
            if not (code and _NOT_A_SHELL in reason.casefold()):
                break
        if not git_bash and pane_driver.git_bash_pane(pane):
            git_bash = True
            deadline = since + _STEP_SECONDS
        if (command or git_bash) and pane_driver.shell_ready(pane):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(_POLL_SECONDS)
    fallback = _UNSAFE_AGENT_ARGS in reason.casefold()
    typed = False
    if fallback:
        current = _pane(pane)
        if current.get("terminal_id") != terminal or current.get("agent"):
            raise HelperError(f"{label} [{pane}] 的終端已變更或已有 agent")
        retry = (*start, "--", *options) if options else start
        code, out, err = pane_driver.run(*retry, timeout=35.0)
        reason = pane_driver.error_text(err or out) if code else ""
    if code and _NOT_A_SHELL in reason.casefold() and pane_driver.shell_ready(pane):
        # Windows 的 Git Bash 是啟動器底下再一個 bash,herdr 0.9.5 一直當成忙碌(2026-12-23 實測);
        # shell_ready 認得這個形狀,確認真的閒著就直接在 shell 打指令啟動
        pane_driver.type_into_shell(
            pane, " ".join((command or pane_agents.KINDS[kind].fresh_command(), *options)),
            None, terminal=terminal,
        )
        code, reason, fallback, typed = 0, "", True, True

    def check_hooks() -> None:
        if kind == "codex" and _HOOKS_REVIEW.search(_screen(pane)):
            raise HelperError(f"{label} [{pane}] {_hooks_review(pane)}。")

    def ready() -> bool | None:
        current = _pane(pane)
        if current.get("terminal_id") != terminal:
            raise HelperError(f"{label} [{pane}] 的終端已變更")
        check_hooks()
        if current.get("agent_status") == "blocked":
            raise HelperError(f"{label} [{pane}] 停在確認畫面")
        if (
            current.get("agent") == kind and current.get("agent_status") in pane_driver.STOPPED
            and pane_agents.input_empty(_screen(pane, ansi=True), kind)
        ):
            return True
        return None

    # herdr 的字樣有 "timeout waiting" 和 "timed out waiting" 兩種:只認一種時,慢一點起來的 Claude 都被當成失敗關掉
    timed_out = re.search(r"time(?:d)?[ -]?out waiting for agent startup", reason.casefold()) is not None
    check_hooks()
    if code and not timed_out:
        raise HelperError(f"{label} [{pane}] 啟動未確認。{reason}")
    if fallback:
        _poll(ready, f"{label} [{pane}] 尚未出現空白的 agent 輸入框")
        if typed:
            # agent start 會順便取名;自己打指令啟動的要補上,重開窗格後才認得出是 acg 開的
            _result("agent", "rename", pane, agent_name)
        pane_driver.type_into_agent(pane, kind, "", initial)
    elif timed_out:
        current = _pane(pane)
        if (
            current.get("terminal_id") != terminal
            or current.get("agent") != kind
            or current.get("agent_status") not in _AGENT_STATUSES
        ):
            raise HelperError(f"{label} [{pane}] 啟動未確認。{reason}")


def spawn(kind: str, *, name: str = "", cwd: Path | None = None,
          brief: Path | None = None, prompt: str = "", keep: bool = False, account: str = "",
          model: str | None = None, effort: str | None = None) -> str:
    """Offer idle helpers in the caller's tab, or start one in a new pane.

    `account` picks an Antigravity account; without it agy starts as the default one.

    A new helper is for this one job and is closed after it reported, unless `keep`.
    """
    from . import helper_watch

    if kind not in _TOOL_NAMES:
        raise ValueError(f"不支援的 agent：{kind}")
    launch = _launch_options(kind, model, effort)
    if account and kind != "agy":
        raise ValueError("--account 只適用於 agy;Codex 會自己挑額度剩最多的帳號")
    chosen = agy_accounts.find(account) if account else None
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
            # Codex 的工具在共用的背景程序裡跑,HERDR_PANE_ID 可能是別格:由 pane_driver 判斷
            me = pane_driver.self_pane()
            if not me:
                raise HelperError("無法確認目前所在的 herdr 窗格")
            caller = _pane(me)
            lead = _field(caller, "pane_id")
            _field(caller, "tab_id")
            panes = _panes()
            candidates = [
                pane for pane in _idle_helpers(panes, caller, kind)
                if chosen is None or _agy_home(_field(pane, "pane_id")) == str(chosen.home)
            ]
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
            if not keep:
                initial += (
                    "這是一次性的工作，回報後這個窗格會自動關閉，所以要交的檔案先存好，結果寫在回報裡。"
                    "回報不要加 --wait，加了算提問、不算回報。"
                )
            if brief:
                # 路徑原樣放在「」裡:json 的跳脫會讓 Windows 路徑變成雙反斜線
                initial += f" 請讀取交辦檔「{brief}」並照做。"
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
            created = _new_pane(caller, panes, options)
            pane = _field(created, "pane_id")
            terminal = _field(created, "terminal_id")
            target = _state_path(pane)
            registered = True
            helper_watch.forget(target)   # 這個編號以前的小弟留下的
            _write_text_atomic(
                target,
                json.dumps({
                    "terminal_id": terminal,
                    "name": helper,
                    "agent_name": _managed_agent_name(terminal),
                    **helper_watch.new_record(pane, caller, kind, directory, title, keep=keep),
                }) + "\n",
            )
            label = _label(helper, kind, title)
            _result("pane", "rename", pane, label)

        with pane_driver.pane_lock(pane):
            if _pane(pane).get("terminal_id") != terminal:
                raise HelperError(f"{label} [{pane}] 的終端已變更")
            if kind == "codex" and best and os.name != "nt":
                _prepare_codex_shell(pane, terminal, best)
            if chosen is not None:
                _prepare_agy(chosen)
                _start_helper(
                    pane, terminal, kind, label, initial,
                    command=pane_agents.AGY.fresh_command(home=str(chosen.home)),
                )
            else:
                _start_helper(pane, terminal, kind, label, initial, options=launch)
    except (Exception, KeyboardInterrupt) as exc:
        if created is not None:
            try:
                _close_failed_spawn(created, registered)
            except (HelperError, OSError, RuntimeError, ValueError) as cleanup:
                raise HelperError(f"{exc}。清理新窗格失敗：{cleanup}") from exc
        raise
    if keep:
        return f"已啟動 {label} [{pane}]，做完會留著"
    helper_watch.ensure_running()
    minutes = int(helper_watch.CLOSE_AFTER // 60)
    return f"已啟動 {label} [{pane}]，回報後閒置 {minutes} 分鐘會自動關閉（要留著：acg agents keep {pane}）"


def _new_pane(caller: dict, panes: list[dict], options: list[str]) -> dict:
    """A pane next to the caller, or a new tab once the caller's is full."""
    count = sum(pane.get("tab_id") == caller.get("tab_id") for pane in panes)
    if count >= MAX_PANES_PER_TAB:
        workspace = _field(caller, "workspace_id")
        return _record(_result("tab", "create", "--workspace", workspace, *options), "root_pane")
    direction = "down" if count % 2 == 0 else "right"
    split = ("pane", "split", "--pane", _field(caller, "pane_id"), "--direction", direction)
    return _record(_result(*split, *options), "pane")


def open_pane(
    kind: str, cwd: Path, label: str, command: str, *, before: "Callable[[], None] | None" = None,
) -> str:
    """Run `command` in a new pane acg owns and never closes on its own; returns the pane.

    `before` runs once the pane is ready, right before the command is typed.
    """
    from . import helper_watch

    _check_text(command)
    label = "".join(character for character in label if character.isprintable()) or kind
    me = pane_driver.self_pane()
    if not me:
        raise HelperError("請在 herdr 窗格內執行")
    caller = _pane(me)
    created = _new_pane(caller, _panes(), ["--cwd", str(cwd), "--no-focus"])
    try:
        pane, terminal = _field(created, "pane_id"), _field(created, "terminal_id")
        helper_watch.forget(_state_path(pane))
        _write_text_atomic(_state_path(pane), json.dumps({
            "terminal_id": terminal, "name": label.partition("（")[0],
            "agent_name": _managed_agent_name(terminal),
            **helper_watch.new_record(pane, caller, kind, cwd, label, keep=True),
        }) + "\n")
        _result("pane", "rename", pane, label)
        _poll(lambda: pane_driver.shell_ready(pane) or None, f"窗格 {pane} 的 shell 沒有準備好")
        if before is not None:
            before()
        pane_driver.type_into_shell(pane, command, None, terminal=terminal)
    except (Exception, KeyboardInterrupt):
        _close_failed_spawn(created, True)
        raise
    return pane


def send(pane: str, text: str) -> str:
    _check_text(text)
    current = _pane(pane)
    pane = _field(current, "pane_id")
    kind = current.get("agent")
    if kind not in _TOOL_NAMES or current.get("agent_status") not in {"idle", "working", "done"}:
        raise HelperError(f"窗格 {pane} 沒有可收訊息的 agent")
    shown = str(current.get("label") or pane)
    with pane_driver.pane_lock(pane):
        if _pane(pane).get("terminal_id") != current.get("terminal_id"):
            raise HelperError(f"窗格 {pane} 的終端已更換")
        _, owner = _owner(current)
        # 給幫手的工作跟訊息一樣可以排進忙碌中的 agent;停在確認畫面或有草稿就拒絕
        pane_driver.type_into_agent(pane, kind, "", text, allow_working=True)
        helper = owner.get("name")
        if owner:
            from . import helper_watch

            helper_watch.note_asked(pane)
        if isinstance(helper, str) and helper:
            label = _label(helper, kind, _task_title(text))
            try:
                if _pane(pane).get("terminal_id") != current.get("terminal_id"):
                    raise HelperError(f"窗格 {pane} 的終端已更換")
                _result("pane", "rename", pane, label)
            except HelperError as exc:
                return f"已送給 {shown}，更新標籤失敗。{exc}"
            return f"已送給 {label} [{pane}]"
    return f"已送給 {shown}"


def close(pane: str, *, unless: "Callable[[], str] | None" = None, only_if_reopens: bool = False) -> str:
    """Close a helper pane acg made; `unless` is asked last, under the lock, for a reason not to."""
    from . import helper_watch

    current = _pane(pane)
    pane = _field(current, "pane_id")
    with pane_driver.pane_lock(pane):
        current = _pane(pane)
        key, owner = _owner(current)
        if not owner:
            raise HelperError(f"窗格 {pane} 不是 acg 建立的幫手窗格")

        target = None
        archived = ""
        kind = str(current.get("agent") or "")
        pid = pane_agents.pane_pid(pane, kind) if kind in _TOOL_NAMES and kind != "codex" else None
        if kind == "codex":
            archived = "，無法驗證 Codex thread，略過封存"
            try:
                pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
                if pid is not None and pane_driver.foreground(pane, pid):
                    target = codex_archive.pane_rollout(pid, current.get("cwd"), _codex_session(current))
            except (HelperError, OSError, RuntimeError, ValueError):
                pass

        closing = helper_watch.describe(current, owner, pid, target)
        if current.get("terminal_id") != _pane(pane).get("terminal_id"):
            raise HelperError(f"窗格 {pane} 的終端已更換")
        if only_if_reopens and not closing.get("session"):
            return f"沒有關閉 {pane}：認不出裡面的對話，關了接不回來"
        if unless is not None and (reason := unless()):
            return f"沒有關閉 {pane}：{reason}"
        _result("pane", "close", pane)
        helper_watch.forget(key)
        if closing.get("session"):
            helper_watch.remember(closing)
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
    back = f"，要接回：acg agents reopen {closing['session'][:8]}" if closing.get("session") else ""
    return f"已關閉 {pane}{archived}{back}"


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


def _codex_session(pane: dict) -> str:
    session = pane_agents.herdr_session_id(pane).lower()
    return session if re.fullmatch(_UUID, session) else ""


def _reattach(pane: str, terminal: str, command: str, old_pid: int) -> str:
    """After a failed switch, resume the confirmed thread under the old account if the pane is a bare shell."""
    def back() -> bool | None:
        try:
            if pane_driver.agent(pane) is not None:
                return False
        except pane_driver.HerdrUnavailable:
            return None
        return True if pane_driver.shell_ready(pane, old_pid) else None

    try:
        bare = _poll(back, f"窗格 {pane} 沒有回到 shell")
    except HelperError:
        return f"窗格 {pane} 沒有確認回到 shell,沒有再打字;請手動確認"
    if not bare:
        return f"窗格 {pane} 裡還有 Codex(新帳號那個),沒有用原帳號再接一次"
    try:
        pane_driver.type_into_shell(pane, command, old_pid, terminal=terminal)
    except HelperError as exc:
        return f"用原帳號接回失敗:{exc};請手動執行 {command}"
    settled, err = pane_driver.wait_settled(pane, pane_agents.CODEX, _STEP_SECONDS)
    if settled is None:
        return f"已用原帳號打了接回指令,但{err}"
    return "已用原帳號接回原對話"


def _switch(
    pane: str, terminal: str, old_pid: int, old: Path, new: Path, sqlite_home: Path,
) -> str:
    codex = pane_agents.CODEX
    if _pane(pane).get("terminal_id") != terminal:
        raise HelperError(f"窗格 {pane} 的終端已更換")
    # 退出前用 /status 讀這一格自己的 thread:herdr 的值可能是別格的(共用背景程序)
    session = pane_driver.codex_status_session(pane, old_pid)
    original = codex.resume_command(session, home=str(old), sqlite_home=str(sqlite_home))
    target = codex.resume_command(session, home=str(new), sqlite_home=str(sqlite_home))
    _check_text(original)
    _check_text(target)
    printed = pane_driver.exit_agent(pane, codex, session, old_pid)

    # 從這裡開始舊的 Codex 已經離開:任何失敗都用確認過的 id 與原帳號接回,絕不留空 shell
    if printed and printed != session:
        back = codex.resume_command(printed, home=str(old), sqlite_home=str(sqlite_home))
        note = _reattach(pane, terminal, back, old_pid)
        raise HelperError(
            f"窗格 {pane} 退出前 /status 是 {session},離開時 Codex 印出 {printed};沒有換帳號。{note}"
        )

    quiet = 0

    def resumed() -> int | None:
        nonlocal quiet
        row = _pane(pane)
        if row.get("terminal_id") != terminal:
            raise HelperError(f"窗格 {pane} 的終端已更換")
        if _HOOKS_REVIEW.search(_screen(pane)):
            raise HelperError(f"窗格 {pane} {_hooks_review(pane, new)}。")
        pid = pane_agents.pane_pid(pane, codex)
        env = pane_agents.codex_env(pid)
        if not (
            pid and pid != old_pid and env.get("CODEX_HOME") == str(new)
            and env.get("CODEX_SQLITE_HOME") == str(sqlite_home)
            and pane_driver.foreground(pane, pid)
        ):
            quiet = 0
            return None
        stopped = row.get("agent") == "codex" and row.get("agent_status") in pane_driver.STOPPED
        quiet = quiet + 1 if stopped else 0
        return pid if quiet >= pane_agents.QUIET_POLLS else None

    try:
        pane_driver.type_into_shell(pane, target, old_pid, terminal=terminal)
        new_pid = _poll(resumed, f"窗格 {pane} 的新帳號 Codex 沒有確認啟動")
        actual = pane_driver.codex_status_session(pane, new_pid)
        if actual != session:
            raise HelperError(f"窗格 {pane} 接回 {actual}，預期是 {session}")
    except HelperError as exc:
        raise HelperError(f"{exc}。{_reattach(pane, terminal, original, old_pid)}") from exc
    return f"窗格 {pane} 已切換至 {new.name}，對話 ID 維持 {session}"


def _agy_home(pane: str) -> str:
    pid = pane_agents.pane_pid(pane, pane_agents.AGY)
    return pane_agents.account_env(pane_agents.AGY, pid).get("HOME", "")


def _prepare_agy(account: agy_accounts.Account) -> None:
    try:
        agy_accounts.ensure(str(account.home))
    except (agy_accounts.AccountError, OSError) as exc:
        raise HelperError(str(exc)) from exc


def _switch_agy(pane: str, account: str) -> str:
    """Resume an Antigravity conversation as another account.

    The lead agent or the user decides from the quota; no hook does this in
    the background as for Codex, since frequent rotation can get the
    accounts suspended.
    """
    from . import agents_restart

    known = agy_accounts.accounts()
    if len(known) < 2:
        raise HelperError("這台只有一個 Antigravity 帳號;先用 acg agents agy-accounts setup 加第二個")
    if pane == pane_driver.self_pane():
        raise HelperError("這是目前所在的窗格;請從別的窗格切換")
    current = _agy_home(pane)
    if not current:
        raise HelperError(f"讀不到窗格 {pane} 現在用哪個 Antigravity 帳號（需要 /proc），不換帳號")
    others = [found for found in known if str(found.home) != current]
    if not account and len(others) > 1:
        raise HelperError(f"要換到哪個帳號?加 --account({'、'.join(found.name for found in others)})")
    target = agy_accounts.find(account) if account else others[0]
    if str(target.home) == current:
        raise HelperError(f"窗格 {pane} 已經是 {target.name}")
    if not agy_accounts.usage(target.home)[0]:
        raise HelperError(f"{target.name} 還沒登入;先執行 agy {target.name} 登入")
    _prepare_agy(target)
    outcome = agents_restart.restart_pane(pane, agy_home=str(target.home))
    if outcome.status != "restarted":
        raise HelperError(outcome.detail)
    if _agy_home(pane) != str(target.home):
        raise HelperError(f"窗格 {pane} 接回了原本的對話,但確認不了是不是 {target.name};請到那格看")
    return f"窗格 {pane} 已切換至 {target.name},對話不變"


def switch_account(pane: str, *, home: str = "", account: str = "") -> str:
    """Resume a conversation under another local account after the old process exits."""
    if _pane(pane).get("agent") == "agy":
        return _switch_agy(pane, account)
    if account:
        raise HelperError("--account 只適用於 Antigravity;Codex 會自己挑額度剩最多的帳號")
    homes: list[Path] = keepalive_runner.codex_homes()
    if len(homes) < 2:
        raise HelperError("這台機器至少要有兩個 Codex 帳號才能切換")
    current = _pane(pane)
    pane = _field(current, "pane_id")
    terminal = _field(current, "terminal_id")
    with pane_driver.pane_lock(pane):
        if not pane_agents._is_proc_available(pane_agents.PROC_ROOT):
            raise HelperError(
                f"無法讀取窗格 {pane} 的 Codex 環境變數（CODEX_HOME／CODEX_SQLITE_HOME，需要 /proc），不換帳號"
            )
        pid = pane_agents.pane_pid(pane, pane_agents.CODEX)
        if current.get("agent") != "codex" or pid is None:
            raise HelperError(f"確認不了窗格 {pane} 的 Codex 行程")
        env = pane_agents.codex_env(pid)
        # 沒設 CODEX_HOME 的 Codex 用預設目錄
        old = Path(env.get("CODEX_HOME") or str(paths.CODEX_HOME))
        sqlite_home = Path(env.get("CODEX_SQLITE_HOME") or str(old))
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
        return _switch(pane, terminal, pid, old, new, sqlite_home)
