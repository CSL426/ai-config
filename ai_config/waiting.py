"""Which sessions have stopped and are waiting for the user, and what each one asked.

Nothing runs in the background and no model is asked: when the user runs
`acg waiting`, the last reply of every idle session is read from the files its
tool already keeps, and its questions are picked out. Saved SSH machines are
asked by running the same command there.

A question is only recognised by its question mark. A session that stopped
without one is listed apart instead of being guessed at.
"""

import json
import re
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from pathlib import Path

from . import messaging, transcripts
from .subproc import UTF8, no_window

QUESTION, DIALOG, STOPPED = "question", "dialog", "stopped"
_STATES = (QUESTION, DIALOG, STOPPED)
_BUSY = {"busy", "working", "active", "running"}
_TAIL_BYTES = 512 * 1024
# 結論和要使用者決定的事都在回覆最後;前面的問句多半是引述或自問自答
_TAIL_LINES = 14
_MAX_ASKS = 3
_MAX_TEXT = 160
_SSH_TIMEOUT = 30.0
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069]+")
_FENCE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1[ \t]*$", re.MULTILINE | re.DOTALL)
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
# 全形標點用編碼寫:編輯時很容易被換成半形,看不出差別
_SENTENCE = re.compile("[^\u3002!\uff01?\uff1f\\n]*[?\uff1f]")


@dataclass
class Waiting:
    state: str
    tool: str
    name: str
    cwd: str = ""
    # ISO 8601 UTC,最後一則回覆的時間;不知道就是空字串
    since: str = ""
    asks: "tuple[str, ...]" = ()
    pane: str = ""
    machine: str = ""


def _clean(text: str) -> str:
    """One printable line: a reply may quote anything, terminal escapes included."""
    line = " ".join(_CONTROL.sub(" ", text).split())
    return line if len(line) <= _MAX_TEXT else line[:_MAX_TEXT - 1] + "…"


def questions(reply: str) -> "tuple[str, ...]":
    """The questions near the end of a reply, in the order they were asked."""
    body = _LINK.sub(r"\1", _FENCE.sub("", reply))
    lines = [line for line in body.splitlines() if line.strip()][-_TAIL_LINES:]
    found = []
    for line in lines:
        # 引述別人的話、表格不是在問使用者
        if line.lstrip().startswith((">", "|")):
            continue
        plain = re.sub(r"^\s*(?:[-*+]|\d+[.)\u3001]|#+)\s+", "", line).replace("**", "").replace("`", "")
        found.extend(_clean(match.strip(" :\uff1a")) for match in _SENTENCE.findall(plain))
    return tuple(ask for ask in dict.fromkeys(found) if len(ask) > 1)[-_MAX_ASKS:]


def _last_line(reply: str) -> str:
    lines = [_clean(line) for line in _LINK.sub(r"\1", _FENCE.sub("", reply)).splitlines()]
    lines = [line for line in lines if line]
    # 最後一行常只是一個結尾詞,看不出在講什麼
    return next((line for line in reversed(lines) if len(line) > 8), lines[-1] if lines else "")


def _tail_records(path: Path) -> "list[dict]":
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - _TAIL_BYTES))
            lines = handle.read().splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _parts(record: dict) -> "list[dict]":
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [part for part in content if isinstance(part, dict)] if isinstance(content, list) else []


def _asked_in_dialog(part: dict) -> "tuple[str, ...]":
    asked = part.get("input")
    listed = asked.get("questions") if isinstance(asked, dict) else None
    return tuple(
        _clean(item["question"]) for item in listed if isinstance(item, dict) and isinstance(item.get("question"), str)
    ) if isinstance(listed, list) else ()


def claude_reply(session: str) -> "tuple[str, str, tuple[str, ...]]":
    """(last reply, when, questions of an open question dialog) of a Claude conversation."""
    for path in reversed(transcripts._transcripts(session)):
        answered = set()
        for record in reversed(_tail_records(path)):
            if record.get("isSidechain") or record.get("type") not in ("user", "assistant"):
                continue
            parts, when = _parts(record), str(record.get("timestamp") or "")
            answered.update(part.get("tool_use_id") for part in parts if part.get("type") == "tool_result")
            if record["type"] == "user":
                continue
            for part in parts:
                if part.get("name") == "AskUserQuestion" and part.get("id") not in answered:
                    return "", when, _asked_in_dialog(part)
            text = "\n".join(str(part.get("text", "")) for part in parts if part.get("type") == "text").strip()
            if text:
                return text, when, ()
    return "", "", ()


def codex_reply(home: Path, thread: str) -> "tuple[str, str]":
    if not transcripts._SESSION_ID.fullmatch(thread):
        return "", ""
    for path in sorted((home / "sessions").glob(f"*/*/*/rollout-*{thread}.jsonl"), reverse=True):
        for record in reversed(_tail_records(path)):
            payload = record.get("payload")
            if isinstance(payload, dict) and payload.get("type") == "task_complete":
                return str(payload.get("last_agent_message") or ""), str(record.get("timestamp") or "")
    return "", ""


def here() -> "list[Waiting]":
    """Every session on this machine that has stopped."""
    found = []
    for peer in messaging.list_peers():
        status = peer.status.lower()
        if status in _BUSY:
            continue
        item = Waiting(STOPPED, peer.tool, peer.name, peer.cwd, pane=peer.pane or (peer.id if peer.via else ""))
        reply, dialog = "", ()
        if peer.tool == "claude":
            reply, item.since, dialog = claude_reply(_claude_session(peer))
        elif peer.tool == "codex" and peer.home:
            reply, item.since = codex_reply(peer.home, peer.id)
        if dialog or status in ("blocked", "waiting"):
            item.state, item.asks = DIALOG, dialog
        elif asks := questions(reply):
            item.state, item.asks = QUESTION, asks
        elif peer.tool != "claude" or not reply:
            # Codex、Antigravity 停著多半是做完的小弟,沒有問句就不列
            continue
        else:
            item.asks = (_last_line(reply),)
        item.name = item.name or Path(peer.cwd).name
        found.append(item)
    return found


def _claude_session(peer: "messaging.Peer") -> str:
    """The conversation id; a peer known only by its pane has to be looked up."""
    if transcripts._SESSION_ID.fullmatch(peer.id):
        return peer.id
    listed = messaging._herdr("agent", "list", timeout=5.0) or {}
    agents = (listed.get("result") or {}).get("agents")
    for agent in agents if isinstance(agents, list) else []:
        if isinstance(agent, dict) and agent.get("pane_id") == peer.id:
            session = agent.get("agent_session")
            return str(session.get("value") or "") if isinstance(session, dict) else ""
    return ""


# ─── other machines ───────────────────────────────────────────────


def ssh_machines() -> "list[tuple[str, str]]":
    """(label, SSH target) of the machines saved with `herdr machine add`."""
    from . import pane_driver

    code, out, _err = pane_driver.run("machine", "list", "--json", timeout=10)
    try:
        saved = json.loads(out) if code == 0 else []
    except ValueError:
        return []
    return [
        (str(entry["label"]), str(entry["target"])) for entry in saved if isinstance(saved, list)
        and isinstance(entry, dict) and entry.get("enabled") and entry.get("label") and entry.get("target")
        # 開頭是 - 會被 ssh 當成選項
        and not str(entry["target"]).startswith("-")
    ]


def parse(raw: str, machine: str) -> "list[Waiting]":
    """What another machine printed. It is that machine's text: only known fields, one clean line each."""
    listed = json.loads(raw)
    if not isinstance(listed, list):
        raise TypeError("not a list")
    known = {field.name for field in fields(Waiting)} - {"asks", "machine"}
    found = []
    for entry in listed:
        if not isinstance(entry, dict) or entry.get("state") not in _STATES:
            continue
        asks = entry.get("asks")
        found.append(Waiting(
            **{key: _clean(str(entry.get(key) or "")) for key in known},
            asks=tuple(_clean(str(ask)) for ask in asks[:_MAX_ASKS]) if isinstance(asks, list) else (),
            machine=machine,
        ))
    return found


def _ask(label: str, target: str) -> "tuple[list[Waiting], str]":
    # 非互動的 ssh 不讀 .bashrc,~/.local/bin 不一定在 PATH 裡
    command = 'PATH="$HOME/.local/bin:$PATH"; ai-config waiting --json --here'
    try:
        done = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", target, f"sh -c {shlex.quote(command)}"],
            capture_output=True, text=True, **UTF8, check=False, timeout=_SSH_TIMEOUT, stdin=subprocess.DEVNULL,
            creationflags=no_window(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return [], "連不上"
    if done.returncode == 255:
        return [], "連不上"
    try:
        return parse(done.stdout.strip().splitlines()[-1], label), ""
    except (ValueError, TypeError, IndexError, RecursionError):
        return [], "那台的 acg 還沒有這個指令,先更新"


def everywhere() -> "tuple[list[Waiting], list[tuple[str, str]]]":
    """Sessions here and on every saved machine, and the machines that could not answer with why."""
    machines = ssh_machines()
    with ThreadPoolExecutor(max_workers=max(1, len(machines))) as pool:
        answers = list(pool.map(lambda pair: _ask(*pair), machines))
    found = here()
    silent = []
    for (label, _target), (items, why) in zip(machines, answers, strict=True):
        found.extend(items)
        if why:
            silent.append((label, why))
    return found, silent


def dump(items: "list[Waiting]") -> str:
    return json.dumps([asdict(item) for item in items], ensure_ascii=False)


def age(since: str, now: "datetime | None" = None) -> str:
    try:
        seconds = ((now or datetime.now(UTC)) - datetime.fromisoformat(since)).total_seconds()
    except (ValueError, TypeError):
        return ""
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} 分鐘"
    return f"{int(seconds // 3600)} 小時" if seconds < 86400 else f"{int(seconds // 86400)} 天"
