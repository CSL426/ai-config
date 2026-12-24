"""Shared per-agent facts and host inspection for Claude, Codex, and agy in herdr panes.

Each supported CLI agent differs in a small set of verified facts: prompt
marker, new/exit slash commands, how to resume the same session, how to read
its live session id, and how to compare its running binary against the
installed version. Keeping those facts in one module lets handoff restart,
session naming, and pane-agent flows share one source of truth.

Host inspection (`/proc/<pid>/environ`, `/proc/<pid>/exe`, `/proc/<pid>/fd`,
`/proc/locks`) is used on Linux where `/proc` exists. Without `/proc` (macOS
and native Windows), `pane_pid` falls back to `herdr pane process-info` and
`running_exe` falls back to native OS queries (`QueryFullProcessImageNameW` /
`/bin/ps`), while `/proc`-only probes (environ, fd, locks, cmdline) return
empty values instead of guessing.
"""

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import agy_accounts, paths, processes
from .subproc import UTF8

PROC_ROOT = Path("/proc")
ENTER_DELAY = 1.2
QUIET_POLLS = 2

_ENV_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_CODEX_STATUS_LABEL = re.compile(
    r"(?:^|[│┃|›]\s*|\s)Session(?:\s+ID)?\s*:", re.IGNORECASE | re.MULTILINE,
)
_UUID_PREFIX = re.compile(_UUID, re.IGNORECASE)
_SEMVER = re.compile(r"\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)\b")
_CODEX_EXE_VERSION = re.compile(
    r"(?:^|[/\\])releases[/\\](\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)*?)"
    r"(?:-(?:x86_64|aarch64|arm64|i686|armv7)[^/\\]*)?(?:[/\\]|$)"
)
_CLAUDE_EXE_VERSION = re.compile(
    r"(?:^|[/\\])versions[/\\](\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+?)?)(?:\.exe)?(?:\s+\(deleted\))?$",
    re.IGNORECASE,
)
_OLD_EXE_SUFFIX = re.compile(r"\.old(?:\.\d+)?$", re.IGNORECASE)
_CODEX_ENV_KEYS = ("CODEX_HOME", "CODEX_SQLITE_HOME")
_UUID_EXACT = re.compile(rf"^{_UUID}$", re.IGNORECASE)
_HELPER_SUBCOMMANDS = {
    "claude": frozenset({"plugin", "--version", "-V", "--help", "-h"}),
    "codex": frozenset({"app-server", "plugin", "--version", "-V", "--help", "-h"}),
    "agy": frozenset({"plugin", "--version", "-V", "--help", "-h"}),
}
_VERSION_TIMEOUT = 15.0
_SCRIPT_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".sh", ".cmd", ".bat", ".ps1", ".py"})


def _validate_session_id(session: str) -> str:
    cleaned = session.strip()
    if not cleaned:
        raise ValueError("session id cannot be empty")
    if cleaned.startswith("-") or any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned
    ):
        raise ValueError(f"invalid session id: {session!r}")
    return cleaned


def _validate_env_value(name: str, value: str) -> str:
    if any(ch in value for ch in ("\r", "\n", "\0")):
        raise ValueError(f"{name} cannot contain newline or NUL")
    return value


def format_shell_command(argv: list[str]) -> str:
    """Format an argv list (optionally prefixed with VAR=VAL env assignments) for a POSIX shell.

    Unlike `shlex.join`, leading `NAME=VALUE` entries quote only the value
    (`CODEX_HOME='/path with spaces'`) so shells interpret them as environment
    assignments rather than a command name.
    """
    parts: list[str] = []
    accepting_env = True
    for token in argv:
        if accepting_env:
            match = _ENV_ASSIGNMENT.match(token)
            if match is not None:
                parts.append(f"{match.group(1)}={shlex.quote(match.group(2))}")
                continue
            accepting_env = False
        parts.append(shlex.quote(token))
    return " ".join(parts)


@dataclass(frozen=True)
class Kind:
    """Verified per-agent facts for a CLI agent running in a herdr pane."""

    name: str
    prompt_marker: str
    new_command: str
    exit_command: str
    clear_draft_key: str = ""

    def resume_argv(
        self,
        session: str,
        *,
        home: str = "",
        sqlite_home: str = "",
        rc: bool = False,
    ) -> list[str]:
        """Command tokens to resume `session` in the same pane's shell.

        For Codex, `command codex` bypasses user shell wrapper functions that
        would otherwise override `CODEX_HOME` / `CODEX_SQLITE_HOME`. Use
        `resume_command(...)` (or `format_shell_command(...)`) when typing the
        result into a shell pane so leading `VAR=VAL` entries stay valid
        assignments even if a path contains spaces.
        """
        sid = _validate_session_id(session)
        if self.name == "claude":
            argv = ["claude", "-r", sid]
            if rc:
                argv.append("--rc")
            return argv
        if self.name == "codex":
            argv: list[str] = []
            if home:
                argv.append(f"CODEX_HOME={_validate_env_value('CODEX_HOME', home)}")
            if sqlite_home:
                argv.append(
                    f"CODEX_SQLITE_HOME={_validate_env_value('CODEX_SQLITE_HOME', sqlite_home)}"
                )
            argv.extend(["command", "codex", "resume", sid])
            return argv
        if self.name == "agy":
            return agy_accounts.shell_argv(_validate_env_value("HOME", home), f"--conversation={sid}")
        raise ValueError(f"unsupported agent kind: {self.name!r}")

    def resume_command(
        self,
        session: str,
        *,
        home: str = "",
        sqlite_home: str = "",
        rc: bool = False,
    ) -> str:
        """Shell-safe one-line command string to type into a pane to resume `session`."""
        return format_shell_command(
            self.resume_argv(session, home=home, sqlite_home=sqlite_home, rc=rc)
        )

    def fresh_command(self, *, home: str = "", sqlite_home: str = "", rc: bool = False) -> str:
        """Shell-safe command that starts a brand-new conversation of this agent (no resume)."""
        if self.name == "claude":
            argv = ["claude", "--rc"] if rc else ["claude"]
        elif self.name == "codex":
            argv = []
            if home:
                argv.append(f"CODEX_HOME={_validate_env_value('CODEX_HOME', home)}")
            if sqlite_home:
                argv.append(f"CODEX_SQLITE_HOME={_validate_env_value('CODEX_SQLITE_HOME', sqlite_home)}")
            argv += ["command", "codex"]
        elif self.name == "agy":
            argv = agy_accounts.shell_argv(_validate_env_value("HOME", home))
        else:
            raise ValueError(f"unsupported agent kind: {self.name!r}")
        return format_shell_command(argv)

    def pickup_text(self, thread: str = "") -> str:
        """Text to type into a fresh conversation to claim and resume `thread`."""
        if "\n" in thread or "\r" in thread:
            raise ValueError("交接線名稱不能含換行")
        cleaned = thread.strip()
        if self.name == "claude":
            return f"/acg:pickup {shlex.quote(cleaned)}" if cleaned else "/acg:pickup"
        if not cleaned:
            raise ValueError(f"{self.name} 沒有 /acg:pickup，必須指定交接線名稱才能接手")
        return f"執行 acg memory handoff claim {shlex.quote(cleaned)}，讀完照交接接手"


CLAUDE = Kind(
    name="claude",
    prompt_marker="❯",
    new_command="/clear",
    exit_command="/exit",
)
CODEX = Kind(
    name="codex",
    prompt_marker="›",
    new_command="/new",
    exit_command="/exit",
    clear_draft_key="ctrl+u",
)
AGY = Kind(
    name="agy",
    prompt_marker=">",
    new_command="/clear",
    exit_command="/exit",
    clear_draft_key="ctrl+u",
)
KINDS: dict[str, Kind] = {
    CLAUDE.name: CLAUDE,
    CODEX.name: CODEX,
    AGY.name: AGY,
}


def get_kind(kind: "Kind | str") -> "Kind | None":
    """Return the Kind for a supported agent name, or None if unsupported."""
    if isinstance(kind, Kind):
        return KINDS.get(kind.name)
    return KINDS.get(str(kind).strip().lower())


def _kind_name(kind: "Kind | str") -> str:
    return kind.name if isinstance(kind, Kind) else str(kind).strip().lower()


def input_empty(screen: str, kind: "Kind | str" = CLAUDE) -> bool:
    """Whether the pane's input box holds no user draft (delegates to messaging.input_empty)."""
    from . import messaging

    return messaging.input_empty(screen, _kind_name(kind))


def parse_codex_status_session(screen: str) -> str:
    """Extract the UUID from a Codex `/status` Session tab screen dump; '' if absent."""
    from . import messaging

    plain = messaging._strip_ansi(screen)
    found = ""
    for label in _CODEX_STATUS_LABEL.finditer(plain):
        # 窄窗格會把 UUID 折成好幾行(實測):去掉空白與框線再從標籤後面接起來
        compact = re.sub(r"[\s│┃|]+", "", plain[label.end():label.end() + 400])
        match = _UUID_PREFIX.match(compact)
        if match:
            found = match.group(0)
    return found.lower()


def _is_proc_available(proc_root: Path) -> bool:
    if os.name == "nt" and proc_root == PROC_ROOT:
        return False
    return proc_root.is_dir()


def process_environ(pid: int, *, proc_root: Path = PROC_ROOT) -> dict[str, str]:
    """Read `/proc/<pid>/environ` into a dict; {} when unavailable or unreadable."""
    if pid <= 0 or not _is_proc_available(proc_root):
        return {}
    try:
        raw = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return {}
    values: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if b"=" not in entry:
            continue
        key, val = entry.split(b"=", 1)
        decoded_key = key.decode("utf-8", "replace")
        if decoded_key:
            values[decoded_key] = val.decode("utf-8", "replace")
    return values


def codex_env(pid: "int | None", *, proc_root: Path = PROC_ROOT) -> dict[str, str]:
    """Read `CODEX_HOME` and `CODEX_SQLITE_HOME` from a running Codex process's environ."""
    if pid is None or pid <= 0:
        return {}
    env = process_environ(pid, proc_root=proc_root)
    return {key: env[key] for key in _CODEX_ENV_KEYS if env.get(key)}


def account_env(kind: "Kind | str", pid: "int | None") -> dict[str, str]:
    """What a running agent's environment says about its account; {} for a kind or machine with one."""
    name = kind if isinstance(kind, str) else kind.name
    if name == CODEX.name:
        return codex_env(pid)
    if name == AGY.name and pid:
        return agy_accounts.process_env(process_environ(pid))
    return {}


def herdr_session_id(pane_agent: dict) -> str:
    """Extract a session id from a herdr `agent get` / `agent list` record, or ''."""
    session = pane_agent.get("agent_session")
    if isinstance(session, dict):
        value = session.get("value")
        if isinstance(value, str) and value.strip():
            return value.strip()
    elif isinstance(session, str) and session.strip():
        return session.strip()
    return ""


def claude_session_record(
    pid: "int | None", *, claude_home: "Path | None" = None,
) -> dict:
    """Read `~/.claude/sessions/<pid>.json` for a running Claude pid; {} if absent."""
    if pid is None or pid <= 0:
        return {}
    root = claude_home if claude_home is not None else paths.CLAUDE_HOME
    record_path = root / "sessions" / f"{pid}.json"
    try:
        data = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def is_background_session(session: str, *, claude_home: "Path | None" = None) -> bool:
    """Whether a running Claude background session holds this conversation right now.

    Its record swaps the id on /clear, so an id herdr still reports from
    before a switch no longer matches any record.
    """
    from . import processes

    root = claude_home if claude_home is not None else paths.CLAUDE_HOME
    for path in (root / "sessions").glob("*.json"):
        if not path.stem.isdigit():
            continue
        record = claude_session_record(int(path.stem), claude_home=claude_home)
        held = record.get("sessionId")
        if (
            record.get("kind") == "bg" and isinstance(held, str)
            and held.lower() == session.lower() and processes.pid_alive(int(path.stem))
        ):
            return True
    return False


def _flock_locks_for_pid(pid: int, proc_root: Path) -> set[str]:
    """Device:inode keys (hex major:minor:ino) held via FLOCK by `pid` from /proc/locks."""
    try:
        text = (proc_root / "locks").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    held: set[str] = set()
    pid_str = str(pid)
    for line in text.splitlines():
        fields = line.split()
        if len(fields) > 5 and fields[1] == "FLOCK" and fields[4] == pid_str:
            held.add(fields[5])
    return held


def _dev_ino_key(path: Path) -> str:
    major_fn = getattr(os, "major", None)
    minor_fn = getattr(os, "minor", None)
    if major_fn is None or minor_fn is None:
        return ""
    try:
        st = path.stat()
    except OSError:
        return ""
    return f"{major_fn(st.st_dev):02x}:{minor_fn(st.st_dev):02x}:{st.st_ino}"


def _held_presence_session(
    pid: int, presence_dir: Path, holders: "Callable[[Path], set[int] | None]",
) -> str:
    """The conversation whose lock `pid` holds, asked of the OS instead of /proc.

    Anything short of exactly one lock held by exactly this pid gives '': an
    agent restarted into the wrong conversation is worse than one left alone.
    """
    if not presence_dir.is_dir():
        return ""
    held = []
    for lock in sorted(presence_dir.glob("*.lock")):
        who = holders(lock)
        if who and pid in who:
            held.append(lock.stem)
    return held[0] if len(held) == 1 else ""


def agy_presence_session(
    pid: "int | None",
    *,
    proc_root: Path = PROC_ROOT,
    agy_home: "Path | None" = None,
    holders: "Callable[[Path], set[int] | None] | None" = None,
) -> str:
    """Read an agy process's conversation id from its open `presence/<id>.lock`.

    With /proc that is its open fds and flocks. Without it (native Windows) the
    OS is asked who holds each lock; `holders` replaces that question in tests.
    """
    if pid is None or pid <= 0:
        return ""
    presence_dir = (agy_home if agy_home is not None else paths.AGY_HOME) / "presence"
    if holders is None and not _is_proc_available(proc_root) and proc_root == PROC_ROOT and os.name == "nt":
        from . import file_holders

        holders = file_holders.holders
    if holders is not None and not _is_proc_available(proc_root):
        return _held_presence_session(pid, presence_dir, holders)
    if not _is_proc_available(proc_root):
        return ""
    expected_dirs = {os.path.normcase(os.path.normpath(str(presence_dir)))}
    with contextlib.suppress(OSError):
        expected_dirs.add(os.path.normcase(str(presence_dir.resolve())))

    fd_dir = proc_root / str(pid) / "fd"
    fd_matches: list[str] = []
    if fd_dir.is_dir():
        try:
            entries = sorted(
                fd_dir.iterdir(),
                key=lambda p: (0, int(p.name)) if p.name.isdigit() else (1, p.name),
            )
        except OSError:
            entries = []
        for fd_entry in entries:
            try:
                target = os.readlink(fd_entry)
            except OSError:
                continue
            target = target.removesuffix(" (deleted)")
            target_path = Path(target)
            if target_path.suffix != ".lock" or not target_path.stem:
                continue
            parent_norm = os.path.normcase(os.path.normpath(str(target_path.parent)))
            matched_parent = parent_norm in expected_dirs
            if not matched_parent:
                try:
                    matched_parent = os.path.normcase(str(target_path.parent.resolve())) in expected_dirs
                except OSError:
                    matched_parent = False
            if matched_parent and target_path.stem not in fd_matches:
                fd_matches.append(target_path.stem)

    if len(fd_matches) == 1:
        return fd_matches[0]

    held_keys = _flock_locks_for_pid(pid, proc_root)
    if fd_matches:
        if held_keys:
            for stem in fd_matches:
                if _dev_ino_key(presence_dir / f"{stem}.lock") in held_keys:
                    return stem
        return fd_matches[0]

    if held_keys and presence_dir.is_dir():
        for lock in sorted(presence_dir.glob("*.lock")):
            if _dev_ino_key(lock) in held_keys:
                return lock.stem
    return ""


def session_id(
    pane_agent: dict,
    pid: "int | None" = None,
    *,
    proc_root: Path = PROC_ROOT,
    claude_home: "Path | None" = None,
    agy_home: "Path | None" = None,
) -> str:
    """Session or conversation id for a pane agent without typing into the pane.

    For agy, prefers the live `presence/<id>.lock` fd when `pid` is available
    because `herdr:antigravity_cli` only updates on hook turns (staying stale
    after `/clear`). Otherwise checks herdr's `agent_session` first, then falls
    back to Claude's `~/.claude/sessions/<pid>.json`. Codex without
    `agent_session` returns '' here; callers that allow typing parse `/status`
    with `parse_codex_status_session`.
    """
    kind = _kind_name(str(pane_agent.get("agent") or ""))
    if kind == AGY.name and pid is not None and pid > 0:
        live = agy_presence_session(pid, proc_root=proc_root, agy_home=agy_home)
        if live:
            return live
    from_herdr = herdr_session_id(pane_agent)
    if from_herdr:
        return from_herdr
    if pid is None or pid <= 0:
        return ""
    if kind == CLAUDE.name:
        record = claude_session_record(pid, claude_home=claude_home)
        value = record.get("sessionId")
        return value.strip() if isinstance(value, str) and value.strip() else ""
    return ""


def codex_env_session() -> str:
    """Active Codex thread UUID from Codex's tool-shell environment, or ''."""
    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return ""


def codex_cmdline_session(pid: "int | None", *, proc_root: Path = PROC_ROOT) -> str:
    """Extract the resumed Codex UUID from `/proc/<pid>/cmdline` (`codex ... resume <uuid>`)."""
    if pid is None or pid <= 0 or not _is_proc_available(proc_root):
        return ""
    argv = _read_cmdline(proc_root / str(pid))
    for idx, token in enumerate(argv[:-1]):
        if token == "resume":
            for candidate in argv[idx + 1:]:
                if candidate.startswith("-"):
                    continue
                return candidate.lower() if _UUID_EXACT.fullmatch(candidate) else ""
    return ""


def _normalize_cwd(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    try:
        return os.path.normcase(os.path.normpath(os.path.realpath(cleaned)))
    except OSError:
        return os.path.normcase(os.path.normpath(cleaned))


def pane_cwd(pane_agent: dict) -> str:
    """Return a herdr pane agent's working directory (preferring foreground_cwd over cwd)."""
    for key in ("foreground_cwd", "cwd"):
        raw = pane_agent.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def codex_rollout_cwd(
    session: str,
    *,
    pid: "int | None" = None,
    codex_home: "Path | None" = None,
    proc_root: Path = PROC_ROOT,
) -> str:
    """Read `session_meta.payload.cwd` from `$CODEX_HOME/sessions/**/rollout-*-<id>.jsonl`."""
    sid = session.strip().lower()
    if not _UUID_EXACT.fullmatch(sid):
        return ""

    homes: list[Path] = []
    if codex_home is not None:
        homes.append(codex_home)
    else:
        cenv = codex_env(pid) if proc_root == PROC_ROOT else codex_env(pid, proc_root=proc_root)
        for key in _CODEX_ENV_KEYS:
            val = cenv.get(key, "").strip()
            if val:
                homes.append(Path(val))
        homes.append(paths.CODEX_HOME)

    seen_dirs: set[str] = set()
    pattern = f"rollout-*-{sid}.jsonl"
    for home in homes:
        sessions_dir = home / "sessions"
        try:
            resolved = sessions_dir.resolve()
        except OSError:
            resolved = sessions_dir
        key = os.path.normcase(str(resolved))
        if key in seen_dirs or not resolved.is_dir():
            continue
        seen_dirs.add(key)
        try:
            matches = sorted(resolved.rglob(pattern), key=lambda p: p.name, reverse=True)
        except OSError:
            continue
        for rollout in matches:
            try:
                with rollout.open("r", encoding="utf-8", errors="replace") as handle:
                    first_line = handle.readline()
            except OSError:
                continue
            if not first_line.strip():
                continue
            try:
                record = json.loads(first_line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("type") != "session_meta":
                continue
            payload = record.get("payload")
            cwd = payload.get("cwd") if isinstance(payload, dict) else record.get("cwd")
            if isinstance(cwd, str) and cwd.strip():
                return cwd.strip()
    return ""


def verify_codex_session_cwd(
    session: str,
    pane_agent: dict,
    pid: "int | None" = None,
    *,
    codex_home: "Path | None" = None,
    proc_root: Path = PROC_ROOT,
) -> "tuple[bool, str, str]":
    """Cross-check a Codex thread's rollout `session_meta.cwd` against the pane's cwd.

    Returns `(matched, rollout_cwd, target_pane_cwd)`. Requires both paths to be
    readable and equal after symlink/case normalization; returns `matched=False`
    when the rollout is missing or points to a different directory.
    """
    target_cwd = pane_cwd(pane_agent)
    rollout_cwd = codex_rollout_cwd(
        session, pid=pid, codex_home=codex_home, proc_root=proc_root,
    )
    if not target_cwd or not rollout_cwd:
        return False, rollout_cwd, target_cwd
    return _normalize_cwd(rollout_cwd) == _normalize_cwd(target_cwd), rollout_cwd, target_cwd


def _cwd_match_depth(pane_agent: dict, target_cwd: Path) -> int:
    """Return matching path depth when `target_cwd` is inside the pane's cwd, else -1."""
    best = -1
    for key in ("foreground_cwd", "cwd"):
        raw = pane_agent.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            pane_path = Path(raw).resolve()
        except OSError:
            continue
        if target_cwd == pane_path or target_cwd.is_relative_to(pane_path):
            best = max(best, len(pane_path.parts))
    return best


def resolve_codex_pane(
    codex_thread: str,
    *,
    fallback_pane: str = "",
    cwd: "Path | None" = None,
    require_unique: bool = False,
) -> str:
    """Find the herdr pane whose Codex is running this tool call; '' when not sure.

    Codex 0.174+ runs tool commands under one shared `codex app-server`
    daemon, which keeps `HERDR_PANE_ID` from whichever Codex pane started it
    first, so that variable is only a fallback. The caller is in the middle
    of a tool call, so its pane is `working` and its directory contains the
    tool's cwd. A `codex resume <id>` cmdline only narrows ties: it stays the
    same after `/new` (verified 2026-12-08). herdr's agent_session for Codex
    can belong to another pane and is not used. Callers that act on the
    answer confirm the thread with `/status` first.
    """
    from . import pane_driver

    target = codex_thread.strip().lower()
    if not target:
        return "" if require_unique else fallback_pane
    listed = pane_driver.call("agent", "list", timeout=10.0)
    raw_agents = (listed or {}).get("result", {}).get("agents")
    if not isinstance(raw_agents, list):
        return ""

    codex_panes: dict[str, dict] = {}
    for agent in raw_agents:
        if not isinstance(agent, dict) or agent.get("agent") != CODEX.name:
            continue
        pane_id = str(agent.get("pane_id") or "").strip()
        if pane_id:
            codex_panes[pane_id] = agent

    try:
        target_cwd = (cwd or Path.cwd()).resolve()
    except OSError:
        return ""

    if require_unique:
        # SessionStart can still be idle while a sibling in the same cwd is working.
        matches = [p for p, agent in codex_panes.items() if _cwd_match_depth(agent, target_cwd) >= 0]
        return matches[0] if len(matches) == 1 else ""

    def deepest(candidates: "dict[str, dict]") -> list[str]:
        scored = [(d, p) for p, a in candidates.items() if (d := _cwd_match_depth(a, target_cwd)) >= 0]
        if not scored:
            return []
        top = max(d for d, _p in scored)
        return [p for d, p in scored if d == top]

    working = {p: a for p, a in codex_panes.items() if a.get("agent_status") == "working"}
    inside = {p: a for p, a in working.items() if _cwd_match_depth(a, target_cwd) >= 0}
    if len(inside) == 1:
        return next(iter(inside))
    if len(inside) > 1:
        # cmdline 的 resume id 在 /new 之後還是舊的,不能拿來分勝負
        best = deepest(inside)
        return best[0] if len(best) == 1 else ""

    # 沒有任何 working 的窗格在這個目錄裡(例如手動在 shell 帶著 CODEX_THREAD_ID 執行):
    # 只接受唯一包含這個目錄的 fallback 窗格
    if fallback_pane and fallback_pane in codex_panes and deepest(codex_panes) == [fallback_pane]:
        return fallback_pane
    return ""


def _read_cmdline(entry: Path) -> list[str]:
    try:
        raw = (entry / "cmdline").read_bytes()
    except OSError:
        return []
    parts = [part.decode("utf-8", "replace") for part in raw.split(b"\0")]
    while parts and parts[-1] == "":
        parts.pop()
    return parts


def _read_stat(entry: Path) -> list[str]:
    """/proc/<pid>/stat from the state field on: state, ppid, pgrp, session, tty, tpgid, …"""
    try:
        return (entry / "stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return []


def _stat_number(fields: list[str], index: int) -> int:
    try:
        return int(fields[index])
    except (ValueError, IndexError):
        return 0


def _read_ppid(entry: Path) -> int:
    return _stat_number(_read_stat(entry), 1)


def _matches_proc_kind(entry: Path, kind: Kind) -> "tuple[bool, bool]":
    """Return (matched, is_direct_binary) for one /proc/<pid> directory."""
    try:
        comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        comm = ""
    argv = _read_cmdline(entry)
    argv0 = Path(argv[0]).name if argv and argv[0] else ""
    subcmd = argv[1] if len(argv) > 1 else ""
    excluded = _HELPER_SUBCOMMANDS.get(kind.name, frozenset())

    if comm == kind.name or argv0 == kind.name:
        if subcmd in excluded:
            return False, False
        return True, True

    if (comm in ("node", "nodejs") or argv0 in ("node", "nodejs")) and len(argv) > 1:
        script_path = argv[1].replace("\\", "/")
        script_name = Path(script_path).name
        script_subcmd = argv[2] if len(argv) > 2 else ""
        if script_subcmd in excluded:
            return False, False
        if script_name in (kind.name, f"{kind.name}.js", f"{kind.name}.mjs"):
            return True, False
        if kind == CLAUDE and "@anthropic-ai/claude-code" in script_path:
            return True, False

    return False, False


# 找窗格裡那個可以打字的 agent 時,一次性的執行不算:claude -p(含 -cp、--print=<值>)、
# codex exec(別名 e)。/proc 那邊的比對不排除它們:session_notices 要找的正是最近的那一層
_CLAUDE_PRINT = re.compile(r"-[A-Za-z]*p[A-Za-z]*|--print(?:=.*)?")
_ONE_SHOT_SUBCOMMANDS = {"codex": frozenset({"exec", "e"})}


def _is_one_shot(argv: list[str], kind: Kind) -> bool:
    """`claude -p` or `codex exec`: nobody can type into it, whatever pane it inherited."""
    if kind == CLAUDE:
        return any(_CLAUDE_PRINT.fullmatch(arg) for arg in argv[1:])
    return len(argv) > 1 and argv[1] in _ONE_SHOT_SUBCOMMANDS.get(kind.name, frozenset())


def _herdr_process_matches(row: dict, kind: Kind) -> bool:
    raw_argv = row.get("argv")
    argv = raw_argv if isinstance(raw_argv, list) and all(isinstance(arg, str) for arg in raw_argv) else []
    names = (row.get("name"), row.get("argv0"), argv[0] if argv else None)
    basenames = {
        value.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
        for value in names if isinstance(value, str)
    }
    excluded = _HELPER_SUBCOMMANDS.get(kind.name, frozenset()) | _ONE_SHOT_SUBCOMMANDS.get(
        kind.name, frozenset(),
    )
    if kind == CLAUDE and any(_CLAUDE_PRINT.fullmatch(arg) for arg in argv[1:]):
        return False
    matched_claude_version = kind == CLAUDE and any(
        parse_exe_version(value, kind) for value in names if isinstance(value, str)
    )
    if not matched_claude_version and kind == CLAUDE and any(_SEMVER.fullmatch(b) for b in basenames):
        pid = row.get("pid")
        if type(pid) is int and 0 < pid <= 0xffffffff:
            matched_claude_version = bool(parse_exe_version(processes.executable_path(pid), kind))
    if kind.name in basenames or matched_claude_version:
        return not (len(argv) > 1 and argv[1] in excluded)
    if not basenames.intersection({"node", "nodejs"}) or len(argv) < 2:
        return False
    script = argv[1].replace("\\", "/")
    return (len(argv) < 3 or argv[2] not in excluded) and (
        script.rsplit("/", 1)[-1] in {kind.name, f"{kind.name}.js", f"{kind.name}.mjs"}
        or (kind == CLAUDE and "@anthropic-ai/claude-code/" in script)
    )


def _herdr_pane_pid(pane: str, kind: Kind, socket_path: "str | None") -> "int | None":
    from . import pane_driver

    try:
        if socket_path:
            active_socket = pane_driver.socket()
            if not active_socket or os.path.normcase(os.path.normpath(socket_path)) != os.path.normcase(
                os.path.normpath(active_socket)
            ):
                return None
        info = pane_driver.process_info(pane)
    except pane_driver.PaneError:
        return None
    rows = info.get("foreground_processes")
    if not isinstance(rows, list):
        return None
    candidates = {
        pid for row in rows if isinstance(row, dict) and type(pid := row.get("pid")) is int
        and 0 < pid <= 0xffffffff and _herdr_process_matches(row, kind)
    }
    # Picking an arbitrary match can select a subprocess owned by the actual agent.
    return next(iter(candidates)) if len(candidates) == 1 else None


def pane_pid(
    pane: str,
    kind: "Kind | str",
    *,
    socket_path: "str | None" = None,
    proc_root: Path = PROC_ROOT,
    claude_home: "Path | None" = None,
    agy_home: "Path | None" = None,
) -> "int | None":
    """Find the PID of the interactive `kind` agent running in herdr `pane`.

    Matches processes whose `/proc/<pid>/environ` carries `HERDR_PANE_ID=<pane>`
    (and `HERDR_SOCKET_PATH` when known) and whose process identity matches
    `kind`. Background jobs an agent started inherit both variables, so one-shot
    runs are left out and the process that owns the terminal wins. Without
    `/proc`, require an unambiguous agent in herdr's foreground job.
    """
    resolved_kind = get_kind(kind)
    if not pane or resolved_kind is None:
        return None
    if not _is_proc_available(proc_root):
        return _herdr_pane_pid(pane, resolved_kind, socket_path) if proc_root == PROC_ROOT else None
    if socket_path is None:
        if proc_root == PROC_ROOT:
            from . import messaging

            expected_socket = messaging._herdr_socket()
        else:
            expected_socket = ""
    else:
        expected_socket = socket_path.strip()
    expected_norm = os.path.normpath(expected_socket) if expected_socket else ""

    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None

    candidates: list[tuple[int, bool, Path]] = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        matched, is_direct = _matches_proc_kind(entry, resolved_kind)
        if not matched or _is_one_shot(_read_cmdline(entry), resolved_kind):
            continue
        pid = int(entry.name)
        env = process_environ(pid, proc_root=proc_root)
        if env.get("HERDR_PANE_ID") != pane:
            continue
        if expected_norm:
            proc_sock = env.get("HERDR_SOCKET_PATH", "")
            if not proc_sock or os.path.normpath(proc_sock) != expected_norm:
                continue
        candidates.append((pid, is_direct, entry))

    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0][0]

    candidate_pids = {pid for pid, _, _ in candidates}

    def rank(item: tuple[int, bool, Path]) -> tuple[int, int, int, int, int]:
        pid, is_direct, entry = item
        stat = _read_stat(entry)
        owns_terminal = int(_stat_number(stat, 2) == _stat_number(stat, 5) > 0)
        has_artifact = int(
            (resolved_kind == CLAUDE and bool(claude_session_record(pid, claude_home=claude_home)))
            or (
                resolved_kind == AGY
                and bool(agy_presence_session(pid, proc_root=proc_root, agy_home=agy_home))
            )
        )
        is_root = 1 if _stat_number(stat, 1) not in candidate_pids else 0
        # 平手時選先啟動的。不能比 pid:編號用完會從頭來,後開的反而比較小(2026-12-22)
        return (owns_terminal, 1 if is_direct else 0, has_artifact, is_root, -_stat_number(stat, 19))

    candidates.sort(key=rank, reverse=True)
    return candidates[0][0]


def parse_exe_version(exe_path: str, kind: "Kind | str" = CODEX) -> str:
    """Parse a tool version from a resolved executable path; '' if none matches."""
    if not exe_path:
        return ""
    name = _kind_name(kind)
    if name == CODEX.name:
        match = _CODEX_EXE_VERSION.search(exe_path)
        return match.group(1) if match else ""
    if name == CLAUDE.name:
        match = _CLAUDE_EXE_VERSION.search(exe_path)
        return match.group(1) if match else ""
    return ""


def parse_version_output(text: str) -> str:
    """Extract the first semver from CLI `--version` output; '' if none matches."""
    match = _SEMVER.search(text or "")
    return match.group(1) if match else ""


def running_exe(pid: "int | None", *, proc_root: Path = PROC_ROOT) -> str:
    """Executable path of a running process, or '' when unavailable."""
    if pid is None or pid <= 0:
        return ""
    if not _is_proc_available(proc_root):
        return processes.executable_path(pid) if proc_root == PROC_ROOT else ""
    try:
        return os.readlink(proc_root / str(pid) / "exe")
    except OSError:
        return ""


def installed_exe(kind: "Kind | str", *, binary: "str | None" = None) -> str:
    """Canonical realpath of the installed CLI binary for `kind`, or '' when missing."""
    resolved_kind = get_kind(kind)
    if resolved_kind is None:
        return ""
    exe = _resolve_binary(resolved_kind, binary)
    if not exe:
        return ""
    try:
        return os.path.realpath(exe)
    except OSError:
        return exe


def running_version(
    kind: "Kind | str",
    pid: "int | None",
    *,
    proc_root: Path = PROC_ROOT,
    claude_home: "Path | None" = None,
) -> str:
    """Version of a running pane agent process, or '' when unknown.

    - Claude: `version` from `~/.claude/sessions/<pid>.json`, falling back to
      `/proc/<pid>/exe` (`.../versions/<ver>`).
    - Codex: `/proc/<pid>/exe` (`.../releases/<ver>-<triple>/bin/codex`).
    - agy: '' (in-place binary carries no semver in its path; use `stale` /
      `pane_stale` with `running_exe` and `installed_exe` instead).
    """
    resolved_kind = get_kind(kind)
    if resolved_kind is None or pid is None or pid <= 0:
        return ""
    if resolved_kind == CLAUDE:
        record = claude_session_record(pid, claude_home=claude_home)
        ver = record.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
        return parse_exe_version(running_exe(pid, proc_root=proc_root), CLAUDE)
    if resolved_kind == CODEX:
        return parse_exe_version(running_exe(pid, proc_root=proc_root), CODEX)
    return ""


def _resolve_binary(kind: Kind, binary: "str | None") -> "str | None":
    if binary is not None:
        return binary or None
    found = shutil.which(kind.name)
    if found:
        return found
    from . import claude_plugin

    return claude_plugin._find_binary(kind.name)


def _run_version(binary: str) -> str:
    try:
        done = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            **UTF8,
            stdin=subprocess.DEVNULL,
            timeout=_VERSION_TIMEOUT,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    return parse_version_output((done.stdout or "") + "\n" + (done.stderr or ""))


def installed_version(kind: "Kind | str", *, binary: "str | None" = None) -> str:
    """Installed CLI version on disk for `kind`, or '' when missing/unreadable."""
    resolved_kind = get_kind(kind)
    if resolved_kind is None:
        return ""
    exe = _resolve_binary(resolved_kind, binary)
    if not exe:
        return ""
    if resolved_kind == CODEX:
        try:
            real_exe = str(Path(exe).resolve())
        except OSError:
            real_exe = exe
        from_path = parse_exe_version(real_exe, CODEX)
        if from_path:
            return from_path
    return _run_version(exe)


def _semver_key(
    version: str,
) -> "tuple[int, int, int, int, tuple[tuple[int, int, str], ...]] | None":
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.]+))?", version.strip())
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre = match.group(4)
    if not pre:
        return (major, minor, patch, 1, ())
    pre_parts: list[tuple[int, int, str]] = []
    for part in pre.split("."):
        if part.isdigit():
            pre_parts.append((0, int(part), ""))
        else:
            pre_parts.append((1, 0, part))
    return (major, minor, patch, 0, tuple(pre_parts))


def _exe_stale(running_path: str, installed_path: str) -> "bool | None":
    raw_run = running_path.strip()
    if not raw_run:
        return None
    if raw_run.endswith(" (deleted)") or _OLD_EXE_SUFFIX.search(raw_run):
        return True
    raw_inst = installed_path.strip()
    if not raw_inst:
        return None
    if Path(raw_inst).suffix.lower() in _SCRIPT_SUFFIXES:
        return None
    norm_run = os.path.normcase(os.path.realpath(raw_run))
    norm_inst = os.path.normcase(os.path.realpath(raw_inst))
    return norm_run != norm_inst


def stale(
    running: str = "",
    installed: str = "",
    *,
    running_exe: str = "",
    installed_exe: str = "",
) -> "bool | None":
    """Whether a running pane agent is older than the installed binary; None if unknown.

    Checks both semver (`running` vs `installed`) and executable path
    (`running_exe` vs `installed_exe`):
    - If `running_exe` ends with `.old` (e.g. agy's `agy.<ts>.old` after an
      in-place self-update) or ` (deleted)`, returns True even when `running`
      has no version string.
    - If `running_exe` and `installed_exe` are both native binaries and their
      resolved paths differ, returns True (catches agy and adds a path safety
      net for Codex).
    - If versions are unknown (such as agy) and `running_exe` matches
      `installed_exe`, returns False.
    """
    ver_stale: bool | None = None
    run_ver = running.strip()
    inst_ver = installed.strip()
    if run_ver and inst_ver:
        if run_ver == inst_ver:
            ver_stale = False
        else:
            run_key = _semver_key(run_ver)
            inst_key = _semver_key(inst_ver)
            ver_stale = (inst_key > run_key) if (run_key is not None and inst_key is not None) else True

    exe_result = _exe_stale(running_exe, installed_exe)
    if ver_stale is True or exe_result is True:
        return True
    if ver_stale is False or exe_result is False:
        return False
    return None


def pane_stale(
    kind: "Kind | str",
    pid: "int | None",
    *,
    installed: "str | None" = None,
    installed_exe_path: "str | None" = None,
    binary: "str | None" = None,
    proc_root: Path = PROC_ROOT,
    claude_home: "Path | None" = None,
) -> "bool | None":
    """Convenience staleness check combining a pane process's version and executable path."""
    resolved_kind = get_kind(kind)
    if resolved_kind is None or pid is None or pid <= 0:
        return None
    run_ver = running_version(resolved_kind, pid, proc_root=proc_root, claude_home=claude_home)
    inst_ver = (
        (installed_version(resolved_kind, binary=binary) if run_ver else "")
        if installed is None
        else installed
    )
    run_exe_path = running_exe(pid, proc_root=proc_root)
    inst_exe = (
        installed_exe(resolved_kind, binary=binary)
        if installed_exe_path is None
        else installed_exe_path
    )
    return stale(run_ver, inst_ver, running_exe=run_exe_path, installed_exe=inst_exe)


def resume_argv_for_pid(
    kind: "Kind | str",
    session: str,
    pid: "int | None" = None,
    *,
    home: "str | None" = None,
    sqlite_home: "str | None" = None,
    rc: "bool | None" = None,
    proc_root: Path = PROC_ROOT,
    claude_home: "Path | None" = None,
) -> list[str]:
    """Build resume argv for `kind`, auto-reading per-process env / RC state from `pid`.

    For Codex, fills `CODEX_HOME` and `CODEX_SQLITE_HOME` from
    `/proc/<pid>/environ` unless explicitly overridden. For Claude, keeps
    `--rc` when the old session record carried a `bridgeSessionId` unless
    explicitly overridden.
    """
    resolved_kind = get_kind(kind)
    if resolved_kind is None:
        raise ValueError(f"unsupported agent kind: {kind!r}")
    if resolved_kind == CODEX:
        env = codex_env(pid, proc_root=proc_root) if (home is None or sqlite_home is None) else {}
        return resolved_kind.resume_argv(
            session,
            home=env.get("CODEX_HOME", "") if home is None else home,
            sqlite_home=env.get("CODEX_SQLITE_HOME", "") if sqlite_home is None else sqlite_home,
        )
    if resolved_kind == CLAUDE:
        keep_rc = (
            bool(claude_session_record(pid, claude_home=claude_home).get("bridgeSessionId"))
            if rc is None
            else rc
        )
        return resolved_kind.resume_argv(session, rc=keep_rc)
    return resolved_kind.resume_argv(session)
