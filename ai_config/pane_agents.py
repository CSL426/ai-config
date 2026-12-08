"""Shared per-agent facts and host inspection for Claude, Codex, and agy in herdr panes.

Each supported CLI agent differs in a small set of verified facts: prompt
marker, new/exit slash commands, how to resume the same session, how to read
its live session id, and how to compare its running binary against the
installed version. Keeping those facts in one module lets handoff restart,
session naming, and pane-agent flows share one source of truth.

Host inspection (/proc/<pid>/environ, /proc/<pid>/exe, /proc/<pid>/fd,
/proc/locks) is used only where /proc exists. On Windows (or any platform
without /proc), process inspection returns empty values instead of guessing.
"""

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import paths
from .subproc import UTF8

PROC_ROOT = Path("/proc")
ENTER_DELAY = 1.2
QUIET_POLLS = 2

_ENV_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_CODEX_STATUS_SESSION = re.compile(
    rf"(?:^|[│┃|]\s*|\s)Session(?:\s+ID)?\s*:\s*({_UUID})\b",
    re.IGNORECASE | re.MULTILINE,
)
_SEMVER = re.compile(r"\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)\b")
_CODEX_EXE_VERSION = re.compile(
    r"(?:^|[/\\])releases[/\\](\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)*?)"
    r"(?:-(?:x86_64|aarch64|arm64|i686|armv7)[^/\\]*)?(?:[/\\]|$)"
)
_CLAUDE_EXE_VERSION = re.compile(
    r"(?:^|[/\\])versions[/\\](\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)(?:\s+\(deleted\))?$"
)
_CODEX_ENV_KEYS = ("CODEX_HOME", "CODEX_SQLITE_HOME")
_HELPER_SUBCOMMANDS = {
    "claude": frozenset({"plugin", "--version", "-V", "--help", "-h"}),
    "codex": frozenset({"app-server", "plugin", "--version", "-V", "--help", "-h"}),
    "agy": frozenset({"plugin", "--version", "-V", "--help", "-h"}),
}
_VERSION_TIMEOUT = 15.0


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
            return ["agy", f"--conversation={sid}"]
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
    matches = _CODEX_STATUS_SESSION.findall(plain)
    return matches[-1].lower() if matches else ""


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


def agy_presence_session(
    pid: "int | None",
    *,
    proc_root: Path = PROC_ROOT,
    agy_home: "Path | None" = None,
) -> str:
    """Read an agy process's conversation id from its open `presence/<id>.lock`."""
    if pid is None or pid <= 0 or not _is_proc_available(proc_root):
        return ""
    presence_dir = (agy_home if agy_home is not None else paths.AGY_HOME) / "presence"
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

    Checks herdr's `agent_session` first; then falls back to Claude's
    `~/.claude/sessions/<pid>.json` or agy's open `presence/<id>.lock` fd.
    Codex without `agent_session` returns '' here; callers that allow typing
    parse `/status` with `parse_codex_status_session`.
    """
    from_herdr = herdr_session_id(pane_agent)
    if from_herdr:
        return from_herdr
    kind = _kind_name(str(pane_agent.get("agent") or ""))
    if pid is None or pid <= 0:
        return ""
    if kind == CLAUDE.name:
        record = claude_session_record(pid, claude_home=claude_home)
        value = record.get("sessionId")
        return value.strip() if isinstance(value, str) and value.strip() else ""
    if kind == AGY.name:
        return agy_presence_session(pid, proc_root=proc_root, agy_home=agy_home)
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


def _read_ppid(entry: Path) -> int:
    try:
        fields = (entry / "stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
        return int(fields[1]) if len(fields) > 1 else 0
    except (OSError, ValueError, IndexError):
        return 0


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
    `kind`. Returns None where `/proc` does not exist (including Windows).
    """
    resolved_kind = get_kind(kind)
    if not pane or resolved_kind is None or not _is_proc_available(proc_root):
        return None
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
        if not matched:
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

    def rank(item: tuple[int, bool, Path]) -> tuple[int, int, int, int]:
        pid, is_direct, entry = item
        has_artifact = int(
            (resolved_kind == CLAUDE and bool(claude_session_record(pid, claude_home=claude_home)))
            or (
                resolved_kind == AGY
                and bool(agy_presence_session(pid, proc_root=proc_root, agy_home=agy_home))
            )
        )
        is_root = 1 if _read_ppid(entry) not in candidate_pids else 0
        return (1 if is_direct else 0, has_artifact, is_root, -pid)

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
    - agy: always '' until its in-place update detection is verified.
    """
    resolved_kind = get_kind(kind)
    if resolved_kind is None or pid is None or pid <= 0:
        return ""
    if resolved_kind == CLAUDE:
        record = claude_session_record(pid, claude_home=claude_home)
        ver = record.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
        if _is_proc_available(proc_root):
            try:
                exe = os.readlink(proc_root / str(pid) / "exe")
            except OSError:
                return ""
            return parse_exe_version(exe, CLAUDE)
        return ""
    if resolved_kind == CODEX:
        if not _is_proc_available(proc_root):
            return ""
        try:
            exe = os.readlink(proc_root / str(pid) / "exe")
        except OSError:
            return ""
        return parse_exe_version(exe, CODEX)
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


def stale(running: str, installed: str) -> "bool | None":
    """Whether `running` is older than `installed`; None when either is unknown."""
    run_ver = running.strip()
    inst_ver = installed.strip()
    if not run_ver or not inst_ver:
        return None
    if run_ver == inst_ver:
        return False
    run_key = _semver_key(run_ver)
    inst_key = _semver_key(inst_ver)
    if run_key is not None and inst_key is not None:
        return inst_key > run_key
    return True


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
