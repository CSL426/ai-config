"""Archive the transcript a handoff leaves behind once someone picks it up.

`/clear` starts a new session under the same name, and the old one's
transcript stays in ~/.claude/projects, where `/resume` lists every
session it finds. Handoff, `/clear`, pickup therefore piles up entries
that all carry the one name. When a pickup closes a thread, the session
that wrote it has been replaced, so its transcript moves out of
projects/ into archived-sessions/: still on disk, off the `/resume` list.

Not at SessionEnd, and not straight after it either: other hooks read
the transcript in the background once the session ends (remember waits
up to half a minute for its lock first), and a file moved from under
them is a lost summary. A transcript written to within SETTLE_SECONDS
is left to a detached process that waits out the rest.
"""

import contextlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from .safety import is_reparse_point
from .subproc import background

ARCHIVE_DIR_NAME = "archived-sessions"
SETTLE_SECONDS = 60
SETTLE_ROUNDS = 5
COMMAND = "__retire-transcript"
# 交接檔從共用記憶同步過來,別台機器寫的內容也會進到這裡;
# 只有長得像 session id 的值才能拿去組路徑
_SESSION_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


# 轉到背景之後只會再寫幾行帳務紀錄:標記一定在檔尾附近,不必讀完整份對話
_TAIL_BYTES = 256 * 1024
_COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_COMMAND_MESSAGE = re.compile(r"<command-message>.*?</command-message>", re.DOTALL)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_COMMAND_OUTPUT = re.compile(r"<local-command-std(?:out|err)>(.*?)</local-command-std(?:out|err)>", re.DOTALL)
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# 寫交接的那一輪常會接著回報給老大,那不是新的進度
_REPORTS = tuple(
    f"{name} {verb} " for name in ("acg", "ai-config") for verb in ("msg", "memory handoff")
)


def _claude_home() -> Path:
    from .paths import CLAUDE_HOME

    return CLAUDE_HOME


def archive_root() -> Path:
    return _claude_home() / ARCHIVE_DIR_NAME


def _session(value: str) -> str:
    """The id in canonical lowercase, or "" when it is not one.

    Case matters on the way in: NTFS and APFS match file names without it,
    so an upper-case copy of a live id would slip past every comparison
    below and still find that session's transcript.
    """
    value = (value or "").strip()
    return value.lower() if _SESSION_ID.fullmatch(value) else ""


def _is_live(session: str) -> bool:
    """Whether a running Claude Code still records this id as its session.

    /clear keeps the process and swaps the id in its record, so a cleared
    session no longer appears here. A record that cannot be read could be
    the very session in question, so it counts as live: when unsure, the
    transcript stays where it is.
    """
    from .handoff import _sessions_dir

    root = _sessions_dir()
    if not root.is_dir():
        return False
    for path in root.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        if isinstance(record, dict) and str(record.get("sessionId", "")).lower() == session:
            return True
    return False


def _projects() -> "Path | None":
    projects = _claude_home() / "projects"
    if not projects.is_dir() or is_reparse_point(projects):
        return None
    return projects


def _transcripts(session: str) -> list[Path]:
    projects = _projects()
    return sorted(projects.glob(f"*/{session}.jsonl")) if projects else []


def continued_elsewhere(value: str) -> bool:
    """Whether this conversation was sent to the background and goes on under another id.

    Claude then appends a `continued-in` record, and only bookkeeping after
    it. A user or assistant record after the marker means the conversation
    was resumed here since, so it is this one again.
    """
    session = _session(value)
    for path in _transcripts(session) if session else []:
        # 檔尾只有很長的帳務紀錄時兩種都看不到:改讀整份,不要猜
        for window in (_TAIL_BYTES, 0):
            verdict = _last_turn_moved(path, window)
            if verdict is not None:
                break
        if verdict:
            return True
    return False


def _last_turn_moved(path: Path, window: int) -> "bool | None":
    """True for a trailing `continued-in`, False for a later turn, None when neither shows."""
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - window) if window else 0)
            lines = handle.read().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        kind = record.get("type") if isinstance(record, dict) else None
        if kind == "continued-in":
            return True
        if kind in ("user", "assistant"):
            return False
    return None


def _records(session: str) -> Iterator[dict]:
    for path in _transcripts(_session(session)) if _session(session) else []:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            # 最後一行可能還在寫
            with contextlib.suppress(ValueError, RecursionError):
                record = json.loads(line)
                if isinstance(record, dict):
                    yield record


def _text(record: dict) -> str:
    """What a user or system record says; "" for tool results and everything else."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else record.get("content")
    if isinstance(content, list):
        content = "\n".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    return content if isinstance(content, str) else ""


def command_results(session: str, command: str) -> list[tuple[str, str]]:
    """(arguments, answer) each time `command` (such as "/model") ran in this conversation.

    Claude writes the command and its output as soon as it ran, so this tells
    a refused value from an accepted one without depending on the screen or
    on anyone's status line. An output only belongs to the command directly
    before it: anything else said in between ends the wait for it.
    """
    found: list[tuple[str, str]] = []
    waiting: str | None = None
    for record in _records(session):
        if record.get("type") == "assistant":
            waiting = None
        if record.get("type") not in ("user", "system"):
            continue
        text = _text(record).strip()
        if name := _COMMAND_NAME.match(text) or _COMMAND_NAME.match(_COMMAND_MESSAGE.sub("", text).strip()):
            args = _COMMAND_ARGS.search(text)
            waiting = (args.group(1).strip() if args else "") if name.group(1).strip() == command else None
            text = text[text.rfind("</command-"):].partition(">")[2].strip()
        if output := _COMMAND_OUTPUT.match(text):
            answer = _ANSI.sub("", output.group(1)).strip()
            # 沒有訊息的輸出不是答案,真正的那一筆可能還在後面
            if waiting is not None and answer:
                found.append((waiting, answer))
                waiting = None
        elif text and not name and not record.get("isMeta"):
            waiting = None
    return found


def _is_report(block: dict) -> bool:
    """A tool call that only reports or files the handoff itself, not more work."""
    command = (block.get("input") or {}).get("command") if isinstance(block.get("input"), dict) else None
    return block.get("name") == "Bash" and isinstance(command, str) and command.lstrip().startswith(_REPORTS)


def moved_on_since(session: str, moment: datetime) -> "bool | None":
    """Whether this conversation did anything after `moment`; None when its transcript says nothing.

    Anything counts that a handoff written at `moment` cannot know about: a
    new turn whoever started it (typed text, a picture, a skill, another
    session, a finished background task), a message slipped into the running
    turn, or more tool calls in the turn that wrote the handoff. Closing
    words, `acg msg` replies and local commands such as /model do not.
    """
    seen = False
    opened = False
    for record in _records(session):
        try:
            at = datetime.fromisoformat(str(record.get("timestamp")))
        except ValueError:
            continue
        if at.tzinfo is None or record.get("isSidechain"):
            continue
        seen = True
        if at <= moment:
            continue
        kind = record.get("type")
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
        if kind == "attachment":
            attachment = record.get("attachment")
            if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
                return True
        elif kind == "assistant":
            if opened or any(block.get("type") == "tool_use" and not _is_report(block) for block in blocks):
                return True
        elif kind == "user" and not (blocks and all(block.get("type") == "tool_result" for block in blocks)):
            text = _text(record).lstrip()
            if not record.get("isMeta") and not text.startswith(("<command-", "<local-command-")):
                return True
            origin = record.get("origin")
            if isinstance(origin, dict) and origin.get("kind") == "peer":
                return True
            # /model 這類本機指令不會有回答;skill 會:等看到回答才算新的一輪
            opened = True
    return False if seen else None


def settle_left(value: str, now: "float | None" = None) -> float:
    """Seconds until the transcript has been quiet long enough to move."""
    session = _session(value)
    if not session:
        return 0.0
    now = time.time() if now is None else now
    newest = 0.0
    for transcript in _transcripts(session):
        try:
            newest = max(newest, transcript.stat().st_mtime)
        except OSError:
            continue
    return max(0.0, newest + SETTLE_SECONDS - now) if newest else 0.0


def eligible(value: str, current: str = "") -> bool:
    """A valid id, not this session, and no running session still holds it."""
    session = _session(value)
    if not session or session == (current or "").strip().lower():
        return False
    try:
        return not _is_live(session)
    except OSError:
        return False


def retire(value: str, current: str = "") -> "tuple[list[Path], str]":
    """Move a replaced session's transcript out of `/resume`'s reach.

    Returns what was moved and, when something stood in the way, why.
    Nothing to move (another machine wrote the note, or it was archived
    already) is an empty list and no reason. Never raises: a pickup must
    not fail because its clean-up did.
    """
    if not eligible(value, current):
        return [], ""
    moved: list[Path] = []
    try:
        problem = _move(_session(value), moved)
    except OSError as error:
        problem = f"{type(error).__name__}: {error.strerror or error}"
    return moved, problem


def _move(session: str, moved: list[Path]) -> str:
    """Move each copy; `moved` records progress so a failure midway still reports it."""
    for transcript in _transcripts(session):
        folder = transcript.parent
        if is_reparse_point(folder) or is_reparse_point(transcript):
            return f"略過連結:{transcript}"
        if not transcript.is_file():
            continue
        target = archive_root() / folder.name
        if is_reparse_point(archive_root()) or is_reparse_point(target):
            return f"封存目錄是連結,不搬:{target}"
        sidecar = folder / session
        if sidecar.exists() and (is_reparse_point(sidecar) or not sidecar.is_dir()):
            return f"同名資料夾是連結或不是資料夾,不搬:{sidecar}"
        for destination in (target / transcript.name, target / session):
            if destination.exists() or destination.is_symlink():
                return f"封存目錄已有同名項目:{destination}"
        target.mkdir(parents=True, exist_ok=True)
        # 同名資料夾放的是子代理與工具輸出,跟著 transcript 走;先搬它,
        # 被鎖住的話 transcript 還在原處,/resume 看到的仍是完整的一份
        if sidecar.is_dir():
            sidecar.rename(target / session)
            moved.append(target / session)
        try:
            transcript.rename(target / transcript.name)
        except OSError:
            # 兩樣分開放的話,重試會撞上「封存已有同名資料夾」而永遠搬不完
            if moved and moved[-1] == target / session:
                (target / session).rename(sidecar)
                moved.pop()
            raise
        moved.append(target / transcript.name)
    return ""


def retire_later(value: str, current: str) -> bool:
    """Leave the move to a detached process once the transcript has settled."""
    # 只有驗證過的 session id 才放進子行程的參數;參數是清單、不經過 shell
    value, current = _session(value), _session(current)
    if not value:
        return False
    if getattr(sys, "frozen", False):
        command = [sys.executable, COMMAND, value, current]
    else:
        # -I 加上換掉工作目錄:不然 `-m ai_config` 會先找到所在 repo 裡同名的套件,
        # 認領交接時人可能正站在任何一個專案裡
        command = [sys.executable, "-I", "-m", "ai_config", COMMAND, value, current]
    kwargs: dict = {
        "cwd": str(_claude_home()),
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        **background(),
    }
    try:
        subprocess.Popen(command, **kwargs)
    except OSError:
        return False
    return True


def run_detached(args: list[str]) -> int:
    """The detached half: wait for the transcript to settle, then move it."""
    if len(args) != 2:
        return 1
    value, current = args
    # 等的時候又被寫入就再等;次數有上限,時間戳在未來的檔案不能讓這個行程一直掛著
    for _ in range(SETTLE_ROUNDS):
        left = settle_left(value)
        if left <= 0:
            break
        time.sleep(min(left, SETTLE_SECONDS))
    else:
        from .shared_hooks import _log

        _log(COMMAND, "transcript never went quiet; left in place")
        return 0
    _, problem = retire(value, current)
    if problem:
        from .shared_hooks import _log

        _log(COMMAND, problem)
    return 0
