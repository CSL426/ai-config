"""Handoffs: one work thread's note to whoever picks it up next.

The journal answers "what happened in this project". It cannot answer
"where did my thread get to", because every session in a project appends
to the same files. A handoff is per-thread instead: one file, written
when a session stops, claimed by the session that continues it.

Picking a thread up closes it: the note is delivered, and it records who
took it. There is no "held" state to go stale -- the session that took it
writes a new handoff when it stops, and a second session asking for the
same note is told who already took it. Two machines are caught by push
refusing to overwrite a moved upstream.
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeGuard

from .memory_paths import (
    _read_text,
    _write_text_atomic,
    assert_plain_path,
    is_conflict_copy,
    memory_dir,
    project_key,
)
from .safety import is_reparse_point

HANDOFF_DIR_NAME = "handoff"
ARCHIVE_DIR_NAME = "archive"
# 沒結案的線一個月沒人動才收走:流程是交接、清空、接手,線常常沒人打 done。
# config.json 的 memory_handoff_stale_archive_days 可以改(非負整數),0 表示不依閒置時間收
ARCHIVE_AFTER_DAYS = 30
# 結案(含被接走)的線不會再列出來,留在 handoff/ 只會讓目錄和 Git 差異變雜。
# 等一小時是給「剛結案又反悔」和同一輪裡重寫同名交接的人;
# config.json 的 memory_handoff_done_grace_hours 可以改(非負整數),0 表示立刻收
DONE_GRACE_HOURS = 1
# archive/ 保留多久;只有 acg memory prune 會刪,而且預設只列清單。
# config.json 的 memory_handoff_archive_keep_days 可以改(非負整數),0 表示永不刪
ARCHIVE_KEEP_DAYS = 120
# 被別人接走、已歸檔的線,原作者多久內不能用同名覆寫。以前要等這條線
# 被收走(一個月)才放,這裡維持一樣久,不跟著閒置設定變:那個設定是 0 時
# 防護就整個不見了
TAKEN_GUARD_DAYS = 30
# 一條線放到隔天還沒人接,裡面的進度可能已被別處的工作蓋過去
STALE_AFTER_HOURS = 24
OPEN = "open"
DONE = "done"
_STATES = (OPEN, DONE)

# 不能用 \s*:它會跨過換行,空欄位就把下一行整行吃成自己的值
_FIELD = re.compile(r"^([a-z_]+):[ \t]*(.*)$", re.MULTILINE)
# 只擋路徑分隔符與控制字元。中文工作線名稱要能直接當檔名,不然
# 全部會被濾成同一個 fallback,三條線互相覆蓋
_UNSAFE = re.compile(r"[\x00-\x1f/\\:*?\"<>|]+")
_FRONT = "---\n"


def handoff_dir() -> Path:
    return memory_dir() / HANDOFF_DIR_NAME


def archive_dir() -> Path:
    return handoff_dir() / ARCHIVE_DIR_NAME


def _slug(text: str) -> str:
    cleaned = _UNSAFE.sub("-", text.strip()).strip("-. ")
    # 前後的點會變成隱藏檔或相對路徑;空字串才退回固定名稱
    return cleaned if cleaned and cleaned not in (".", "..") else "thread"


def _sessions_dir() -> Path:
    from .paths import CLAUDE_HOME

    return CLAUDE_HOME / "sessions"


def _session_record_from_ancestors() -> dict:
    """Find an ancestor Claude Code process's sessions/<pid>.json record."""
    from .processes import parent_pid

    root = _sessions_dir()
    if not root.is_dir():
        return {}
    pid = os.getppid()
    for _ in range(6):
        path = root / f"{pid}.json"
        if path.is_file():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
            return record if isinstance(record, dict) else {}
        parent = parent_pid(pid)
        if parent is None or parent <= 1 or parent == pid:
            return {}
        pid = parent
    return {}


def session_id() -> str:
    """This session's own id, or "" when acg was not run from one.

    Prefers CLAUDE_CODE_SESSION_ID when set; falls back to walking ancestor
    PIDs against ~/.claude/sessions/<pid>.json when the variable is unset.
    """
    if "CLAUDE_CODE_SESSION_ID" in os.environ:
        return os.environ["CLAUDE_CODE_SESSION_ID"].strip()
    found = _session_record_from_ancestors().get("sessionId")
    return found.strip() if isinstance(found, str) else ""


def conversation_id() -> str:
    """Current conversation id across Claude, Codex, and Antigravity, or "".

    Matches the identity `memory handoff claim` checks for self-claim
    detection: Claude's session id first, then Codex's lowercased
    `CODEX_THREAD_ID`/`CODEX_SESSION_ID`, then the herdr pane's Claude/agy
    session id (never herdr's value for Codex, which can belong to another pane).
    """
    from . import pane_agents

    me = session_id()
    if me:
        return me
    codex = pane_agents.codex_env_session().lower()
    if codex:
        return codex
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    if not pane:
        return ""
    from .handoff_restart import _agent, _session

    return _session(_agent(pane), pane)


def _session_record() -> dict:
    """What Claude Code keeps about this session in sessions/<pid>.json.

    Internal state, not an interface: anything unreadable is an empty record.
    """
    me = session_id()
    root = _sessions_dir()
    if not me or not root.is_dir():
        return {}
    for path in root.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("sessionId") == me:
            return record
    return {}


def session_name() -> str:
    """The name this session was given, or "" when it has none or it cannot be read.

    The id changes on /clear and the name does not, so the name is what
    ties a handoff to the session that picks it up after clearing.
    """
    name = _session_record().get("name")
    return name.strip() if isinstance(name, str) else ""


def session_home() -> "Path | None":
    """The directory this session was started in, or None outside a session."""
    cwd = _session_record().get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return None
    path = Path(cwd)
    return path if path.is_dir() else None


def home_project(cwd: "Path | None" = None) -> str:
    """The project a thread belongs to: the session's, not wherever its shell wandered.

    A session that works in a repository cloned inside its workspace has
    its shell sitting there; after /clear the new session starts back in
    the workspace and would look under another key.
    """
    return project_key(cwd or session_home()).key


@dataclass
class Handoff:
    path: Path
    thread: str
    project: str
    state: str
    author: str
    claimed_by: str
    session_name: str
    claimed_name: str
    created: str
    updated: str
    body: str

    @property
    def name(self) -> str:
        return self.path.stem


def _split(path: Path) -> "tuple[dict[str, str], str] | None":
    """A note's front-matter fields as written, and its body."""
    # 這個目錄會同步到 Windows,回來可能帶 CRLF。欄位的正規表示式
    # 錨在 $,留著 \r 會讓每個欄位都讀成空的,整份筆記等於消失
    text = _read_text(path).replace("\r\n", "\n")
    if not text.startswith(_FRONT):
        return None
    _, _, rest = text.partition(_FRONT)
    front, sep, body = rest.partition(_FRONT)
    if not sep:
        return None
    return dict(_FIELD.findall(front)), body


def raw_fields(path: Path) -> "dict[str, str] | None":
    """Front-matter fields exactly as written, old states such as claimed included."""
    split = _split(path)
    return None if split is None else {key: value.strip() for key, value in split[0].items()}


def _parse(path: Path) -> "Handoff | None":
    split = _split(path)
    if split is None:
        return None
    fields, body = split
    state = fields.get("state", "").strip()
    # 舊版有「持有中」這個狀態;持有者多半早就不在了,當成還沒人接
    state = OPEN if state == "claimed" else state
    updated = fields.get("updated", "").strip()
    return Handoff(
        path=path,
        thread=fields.get("thread", path.stem).strip(),
        project=fields.get("project", "").strip(),
        state=state if state in _STATES else OPEN,
        author=fields.get("author", "").strip(),
        claimed_by=fields.get("claimed_by", "").strip(),
        session_name=fields.get("session_name", "").strip(),
        claimed_name=fields.get("claimed_name", "").strip(),
        # 這個欄位比筆記晚出現,舊的沒有。退回 updated 只會讓那幾則
        # 看起來像剛開的,不會讀不出來
        created=fields.get("created", "").strip() or updated,
        updated=updated,
        body=body.strip(),
    )


def _render(note: Handoff) -> str:
    lines = [
        _FRONT,
        f"thread: {note.thread}\n",
        f"project: {note.project}\n",
        f"state: {note.state}\n",
        f"author: {note.author}\n",
    ]
    if note.claimed_by:
        lines.append(f"claimed_by: {note.claimed_by}\n")
    if note.session_name:
        lines.append(f"session_name: {note.session_name}\n")
    if note.claimed_name:
        lines.append(f"claimed_name: {note.claimed_name}\n")
    lines.append(f"created: {note.created}\n")
    lines.append(f"updated: {note.updated}\n")
    lines.append(_FRONT)
    return "".join(lines) + "\n" + note.body.strip() + "\n"


def age_in_days(created: str) -> int:
    """Whole days since the thread was opened; 0 when unknown or today."""
    try:
        opened = datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return 0
    return max((datetime.now(UTC) - opened).days, 0)


def age_text(note: "Handoff") -> str:
    """When the thread was opened and, once rewritten, when it was last touched.

    Empty for a thread opened today. Rewriting keeps ``created``, so the age
    alone made a handoff written minutes ago look like a days-old leftover.
    """
    age = age_in_days(note.created)
    if not age:
        return ""
    opened = f"{age} 天前開的"
    idle = hours_since(note.updated)
    if note.updated == note.created or idle is None:
        return opened
    if idle < 1:
        return f"{opened},剛更新"
    if idle < 24:
        return f"{opened},{int(idle)} 小時前更新"
    return f"{opened},{int(idle // 24)} 天前更新"


def hours_since(stamp: str) -> "float | None":
    """Hours since a timestamp; None when it cannot be read."""
    try:
        then = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return max((datetime.now(UTC) - then).total_seconds() / 3600, 0.0)


def short_id(value: str, keep: int = 8) -> str:
    """A session id short enough to read, cut at a segment boundary.

    Ids are uuids, whose first hyphenated segment identifies them. A
    blind slice lands mid-segment on anything shaped differently and
    leaves a trailing hyphen that reads as a truncated word.
    """
    if len(value) <= keep:
        return value
    head = value[:keep]
    # 切在分隔符上,而不是固定字元數:切一半的片段看起來像壞掉的字串
    return head.rstrip("-_") if "-" in head or "_" in head else head


def is_stale(note: "Handoff") -> bool:
    """Whether nobody has touched this thread for long enough to doubt it."""
    idle = hours_since(note.updated)
    return idle is not None and idle >= STALE_AFTER_HOURS


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_all(project: str = "") -> list[Handoff]:
    """Every readable handoff, newest first; optionally one project's."""
    root = handoff_dir()
    if not root.is_dir():
        return []
    notes = []
    for path in sorted(root.glob("*.md")):
        # 衝突副本不是一條線:等人併回原本那份,開場提醒會列出來
        if is_reparse_point(path) or not path.is_file() or is_conflict_copy(path.name):
            continue
        try:
            note = _parse(path)
        except (UnicodeDecodeError, OSError):
            continue
        if note is None:
            continue
        if project and note.project != project:
            continue
        notes.append(note)
    return sorted(notes, key=lambda n: n.updated, reverse=True)


def stale_archive_days() -> int:
    """Days an unfinished thread may sit untouched before it is archived, on this machine."""
    from .config import memory_setting

    return memory_setting("memory_handoff_stale_archive_days", ARCHIVE_AFTER_DAYS)


def done_grace_hours() -> int:
    """Hours a finished thread stays in handoff/ before it is archived, on this machine."""
    from .config import memory_setting

    return memory_setting("memory_handoff_done_grace_hours", DONE_GRACE_HOURS)


def archive_keep_days() -> int:
    """Days an archived thread is kept before prune may delete it; 0 keeps it forever."""
    from .config import memory_setting

    return memory_setting("memory_handoff_archive_keep_days", ARCHIVE_KEEP_DAYS)


def _due_for_archive(note: Handoff, stale_days: float, grace_hours: float) -> bool:
    """Finished an hour ago, or untouched for a month while still open."""
    if note.state == DONE:
        idle = hours_since(note.updated)
        # 讀不到 updated 的結案線退回舊規則,不要因為欄位壞了就馬上搬
        if idle is not None:
            return idle >= grace_hours
    # 0 表示不依閒置時間收:不然每條還沒人接的線都會在下一次 list 被收走
    idle = hours_since(note.updated)
    if stale_days <= 0 or idle is None:
        return False
    # 用小時比,不是整天:30 天是從最後更新起算滿 720 小時
    return idle >= stale_days * 24


def archive_finished(
    older_than_days: "float | None" = None,
    done_after_hours: "float | None" = None,
    *,
    failed: "list[tuple[str, str]] | None" = None,
) -> list[str]:
    """Move finished threads, and threads left untouched for a month, into archive/; say which.

    A finished thread never lists again, so it only makes the directory
    and its Git diff harder to read: it moves once it has been finished
    for ``done_after_hours`` (an hour by default). Picking a thread up
    finishes it too, so a claimed thread follows the same rule. Threads
    are often never closed, though: the usual flow is handoff, /clear,
    pickup, and nobody types `done`, so an open thread nobody has touched
    for ``older_than_days`` is moved as well. The record is kept, not
    deleted: threads get reread months later for why a decision went the
    way it did. Deleting old archived records is `acg memory prune`'s job.

    One thread that cannot move does not stop the rest: give ``failed`` a
    list and each thread left in place is added to it with the reason.
    """
    root = handoff_dir()
    if not root.is_dir():
        return []
    stale_days = stale_archive_days() if older_than_days is None else older_than_days
    grace_hours = done_grace_hours() if done_after_hours is None else done_after_hours
    moved = []
    for listed in load_all():
        if not _due_for_archive(listed, stale_days, grace_hours):
            continue
        # 列出來到搬走之間可能有人重寫了這條線;照檔案現在的樣子再判斷一次
        try:
            note = _parse(listed.path)
        except (UnicodeDecodeError, OSError):
            continue
        if note is None or not _due_for_archive(note, stale_days, grace_hours):
            continue
        # 一條搬不動(archive/ 被換成連結、權限、檔案被鎖)只留下那一條,
        # 其他照搬;不然每個 session 開工都卡在同一條上
        try:
            _move_to_archive(note)
        except (OSError, RuntimeError) as exc:
            if failed is not None:
                failed.append((note.thread, str(exc)))
            continue
        moved.append(note.thread)
    return moved


def _move_to_archive(note: Handoff) -> None:
    target = archive_dir() / note.path.name
    target.parent.mkdir(parents=True, exist_ok=True)
    # 工作線名稱是人取的,「收尾」「release」會重複用。直接搬會
    # 讓先歸檔的那份無聲消失,所以撞名就加上結束的日期
    if target.exists():
        stamp = note.updated[:10] or _now()[:10]
        target = target.with_name(f"{note.path.stem}.{stamp}.md")
        spare = 2
        while target.exists():
            target = target.with_name(f"{note.path.stem}.{stamp}-{spare}.md")
            spare += 1
    assert_plain_path(target, directory=False)
    os.replace(note.path, target)


def _archived(name: str) -> "Handoff | None":
    """The newest archived record of a thread, if it has one.

    A reused name is archived as ``<name>.<date>.md`` (``-N`` on a second
    clash that day), so every such file is a record of the same thread.
    """
    slug = _slug(name)
    root = archive_dir()
    if not root.is_dir():
        return None
    own = re.compile(rf"^{re.escape(slug)}(?:\.\d{{4}}-\d{{2}}-\d{{2}}(?:-\d+)?)?\.md$")
    found: list[Handoff] = []
    for path in root.glob("*.md"):
        if not own.match(path.name):
            continue
        try:
            assert_plain_path(path, directory=False)
            note = _parse(path) if path.is_file() else None
        except (RuntimeError, UnicodeDecodeError, OSError):
            continue
        if note is not None and _slug(note.thread) == slug:
            found.append(note)
    return max(found, key=lambda note: note.updated, default=None)


def _archived_finished(note: Handoff) -> bool:
    """Whether an archived record had ended; the old claimed state counts."""
    if note.state == DONE:
        return True
    try:
        fields = raw_fields(note.path)
    except (UnicodeDecodeError, OSError):
        return False
    return fields is not None and fields.get("state") == "claimed"


def write(
    thread: str, body: str, cwd: "Path | None" = None, *, force: bool = False,
) -> Handoff:
    """Record where this thread got to, for whoever continues it."""
    if not thread.strip():
        raise ValueError("交接需要一個看得懂的工作線名稱")
    if not body.strip():
        raise ValueError("交接內容不能是空的")
    root = handoff_dir()
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{_slug(thread)}.md"
    assert_plain_path(path, directory=False)
    existing: Handoff | None = None
    if not force and not path.is_file():
        # 接走一小時就歸檔了;原作者的 session 之後再寫同名交接,一樣會把別人
        # 接走的線變回待接手,所以跟還沒歸檔時一樣擋到這條線本來會被收走的時候
        archived = _archived(thread)
        if archived is not None and age_in_days(archived.updated) < TAKEN_GUARD_DAYS:
            _refuse_if_taken(archived, thread)
    if path.is_file():
        try:
            existing = _parse(path)
        except (UnicodeDecodeError, OSError) as exc:
            if not force:
                raise ValueError(f"交接格式不正確:{thread}") from exc
        if not force and existing is None:
            raise ValueError(f"交接格式不正確:{thread}")
        if not force:
            # 2026-10-28:Codex 接走 9 秒後,原作者的 session 又寫了一次同名交接,把線變回
            # 待接手、也蓋掉了接手紀錄,之後每個 session 開工都被提醒去接一條已經有人在做的線
            _refuse_if_taken(existing, thread)
    now = _now()
    note = Handoff(
        path=path,
        thread=thread.strip(),
        project=home_project(cwd),
        state=OPEN,
        author=conversation_id() or (existing.author if existing else ""),
        claimed_by="",
        session_name=session_name() or (existing.session_name if existing else ""),
        claimed_name="",
        # 重寫一條線是接著做,不是另一條新的線
        created=existing.created if existing else now,
        updated=now,
        body=body,
    )
    if not force and path.is_file():
        # 讀完到寫入之間有人認領的話,寫之前再看一次
        recheck: Handoff | None = None
        try:
            recheck = _parse(path)
        except (UnicodeDecodeError, OSError) as exc:
            raise ValueError(f"交接格式不正確:{thread}") from exc
        if recheck is None:
            raise ValueError(f"交接格式不正確:{thread}")
        _refuse_if_taken(recheck, thread)
    _write_text_atomic(path, _render(note))
    return note


def _refuse_if_taken(note: "Handoff | None", thread: str) -> None:
    if _taken_by_someone_else(note):
        raise ValueError(
            f"這條線已經被 {taker(note)} 接走了({note.updated}):{thread}。"
            "覆寫會把它變回待接手、蓋掉接手紀錄;要記自己的進度就換個名稱寫新的一條,"
            "確定要覆寫再加 --force"
        )


def _taken_by_someone_else(note: "Handoff | None") -> "TypeGuard[Handoff]":
    """Closed by another session's claim; the taker itself may write it again.

    The taker is recognised by session id or by session name: /clear gives a
    session a new id but keeps its name, and the taker hands back after one.
    """
    if note is None or note.state != DONE or not (note.claimed_by or note.claimed_name):
        return False
    mine_id, mine_name = conversation_id(), session_name()
    if note.claimed_by and note.claimed_by == mine_id:
        return False
    return not (note.claimed_name and note.claimed_name == mine_name)


def _load_or_fail(name: str) -> Handoff:
    path = handoff_dir() / f"{_slug(name)}.md"
    assert_plain_path(path, directory=False)
    if not path.is_file():
        # 結案一小時就歸檔:晚到的第二個 session 該聽到「誰接走了」,不是「沒有這條線」
        archived = _archived(name)
        # 查歸檔的這段時間裡,可能有人剛用同名開了一條新的線
        if archived is not None and _archived_finished(archived) and not path.is_file():
            who = taker(archived)
            if who:
                raise ValueError(f"這條線已經被 {who} 接走並歸檔了({archived.updated}):{name}")
            raise ValueError(f"這則交接已結束並歸檔({archived.updated}):{name}")
        if not path.is_file():
            raise ValueError(f"沒有這則交接:{name}")
    try:
        note = _parse(path)
    except (UnicodeDecodeError, OSError) as exc:
        raise ValueError(f"交接格式不正確:{name}") from exc
    if note is None:
        raise ValueError(f"交接格式不正確:{name}")
    return note


def named_elsewhere(project: str) -> list[Handoff]:
    """Live threads this session's name left under other projects."""
    mine = session_name()
    if not mine:
        return []
    return [
        note for note in load_all()
        if note.state != DONE and note.session_name == mine and note.project != project
    ]


def own_threads() -> list[Handoff]:
    """Every live thread this session's name left for it.

    handoff, /clear, pickup: the same name on both ends, so the session
    need not be told which threads are its own. A session that wound
    several topics down at once writes several threads, and the one that
    picks up after /clear is the same session continuing all of them.
    This project's threads come first; threads written under another
    project (by an older acg, or from a shell inside a nested repository)
    are still this session's when there are none here.
    """
    mine = session_name()
    if not mine:
        raise ValueError("讀不到這個 session 的名稱,請指定要認領的工作線")
    project = home_project()
    candidates = [
        note for note in load_all(project)
        if note.state != DONE and note.session_name == mine
    ] or named_elsewhere(project)
    if not candidates:
        raise ValueError(f"沒有 session「{mine}」留下的工作線,請指定要認領的工作線")
    # 名稱可能撞名(兩個都叫 wifi 的 session):只有同一個 session 寫的才一起接,
    # 出自不同 session 的就交回給人選,不要替別人結案
    if len({note.author for note in candidates}) > 1:
        names = "、".join(f"{note.thread}({note.project})" for note in candidates)
        raise ValueError(f"名稱「{mine}」底下有不同 session 留下的線:{names},請指定")
    return sorted(candidates, key=lambda note: (note.updated, note.created, note.thread))


def others_left_by_this_session(note: Handoff) -> list[Handoff]:
    """This session's other live threads in the same project as `note`.

    Only the same project: those are what a pickup here takes together.
    """
    if not note.author:
        return []
    return [
        other for other in load_all(note.project)
        if other.state != DONE and other.author == note.author
        and _slug(other.thread) != _slug(note.thread)
    ]


def taker(note: "Handoff") -> str:
    """Who picked this thread up, as readably as the note allows."""
    if note.claimed_name:
        return note.claimed_name
    return short_id(note.claimed_by) if note.claimed_by else ""


def written_by_this_session(
    notes: list[Handoff], current: "str | None" = None,
) -> bool:
    """Whether any open thread here was written by the current conversation.

    /clear starts a new session id while keeping the session name. A match on
    author == current session id means pickup was run before clearing.
    """
    me = conversation_id() if current is None else current.strip()
    if not me:
        return False
    return any(note.state != DONE and note.author == me for note in notes)


def claim(name: str) -> Handoff:
    """Pick a thread up: deliver its note and close it, recording who took it.

    The note has done its job once someone has read it. Keeping it open
    as "held" only left a state to go stale when that session ended
    without writing; the taker writes a fresh handoff when it stops.
    """
    note = _load_or_fail(name)
    if note.state == DONE:
        who = taker(note)
        if who:
            raise ValueError(f"這條線已經被 {who} 接走了:{name}")
        raise ValueError(f"這則交接已結束:{name}")
    note.state = DONE
    note.claimed_by = conversation_id()
    note.claimed_name = session_name()
    note.updated = _now()
    _write_text_atomic(note.path, _render(note))
    return note


def claim_own() -> list[Handoff]:
    """Pick up every thread this session's name left, oldest first.

    Asking which one to take only stalled the pickup: whoever runs it
    after /clear is the session that wrote them all. A thread meant for
    someone else is claimed by name instead.
    """
    return [claim(note.thread) for note in own_threads()]



def done(name: str) -> Handoff:
    """Mark a thread finished so it stops showing up as work to pick up."""
    note = _load_or_fail(name)
    note.state = DONE
    # 做完就不再屬於誰:留著接手紀錄,之後用同名開一條新線會被當成搶別人的
    note.claimed_by = ""
    note.claimed_name = ""
    note.updated = _now()
    _write_text_atomic(note.path, _render(note))
    return note


_HEADING = re.compile(r"^#{1,3}\s*(.+?)\s*$", re.MULTILINE)
# 接手的人最先要問的是「還剩什麼」,其次才是「有什麼還不確定」
_WANTED = ("next", "下一步", "unknowns", "待決定", "待辦")


def summary(body: str, limit: int = 70) -> str:
    """The line worth showing in a list: what is left, else the opening.

    A thread written as one prose block hides its open items — one here
    ran to ten thousand characters with three of them buried inside. A
    note that names them under a heading can say so in the list instead.
    """
    sections = {}
    marks = list(_HEADING.finditer(body))
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(body)
        sections[mark.group(1).strip().casefold()] = body[mark.end():end].strip()
    for wanted in _WANTED:
        for name, text in sections.items():
            if not name.startswith(wanted) or not text:
                continue
            # 待辦常寫成「1. **做 X**。說明」;只剝開頭會留下半個粗體記號
            first = text.splitlines()[0].replace("**", "").lstrip("-* ").strip()
            if first:
                return f"{mark_label(name)}{first}"[:limit]
    # 退回第一行時要跳過標題:「## 這條線在做什麼」本身什麼都沒說
    lines = [
        line.strip() for line in body.splitlines()
        if line.strip() and not _HEADING.match(line)
    ]
    return (lines[0] if lines else "")[:limit]


def mark_label(heading: str) -> str:
    return "還剩:" if heading.startswith(("next", "下一步")) else "未定:"
