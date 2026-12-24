"""Several Antigravity accounts on one machine that share everything but the sign-in.

agy has nothing like CODEX_HOME: it keeps its sign-in under the home directory
it is started with. An added account therefore gets a home of its own,
`~/.agy-<name>`, where every entry is a link back to the real one except the
sign-in and a few files about the account, so settings, skills, plugins and
conversations stay one set (checked on Linux 2026-12-24, agy 1.6.3).

Where there is a system credential store (Windows, macOS, a Linux desktop) agy
keeps the sign-in there, one entry for the whole machine. In an SSH session it
uses a file in its home instead, so an added account is always started as one
(checked on Windows and Linux, agy 1.6.3). That is agy's own behaviour and may
change, and an account that silently used the other one's sign-in would be
worse than none: each new agy is first tried with an empty home, and an added
account does not start until that asks to sign in.

Which accounts a machine has is its own business: the names are kept in this
machine's acg config.json, which is never synced.
"""

import contextlib
import itertools
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path

from . import AGY_ACCOUNT_MARKER, config, paths, shell_block
from .autoupdate import state_dir
from .locking import exclusive_lock
from .subproc import UTF8, no_window

CONFIG_KEY = "agy_accounts"
BLOCK_BEGIN = "# >>> acg agy accounts >>>"
BLOCK_END = "# <<< acg agy accounts <<<"
_NAME = re.compile(r"[a-z][a-z0-9-]{0,15}")
# agy 自己的子指令:拿來當帳號名稱的話,`agy usage` 就分不出是哪個意思
_SUBCOMMANDS = frozenset({
    "acp", "agent", "agents", "agentview", "changelog", "conversations", "help", "install", "login",
    "logout", "mcp", "mic-serve", "models", "plugin", "plugins", "remote-control", "server", "update", "usage",
})
_CLI = ".gemini/antigravity-cli/"
# 各資料夾裡不共用的項目。登入檔的名稱隨版本改過(1.6.3 起多了 -unified),所以整個字首都不共用:
# 接到另一個帳號的登入檔,兩個帳號就會互相蓋掉
_OWN = (
    ("", (".agy-*", ".gemini", ".config", AGY_ACCOUNT_MARKER)),
    (".config/", ("antigravity",)),
    (".gemini/", ("antigravity-cli", "oauth_creds.json", "google_accounts.json", "installation_id")),
    (_CLI, (
        "antigravity-oauth-token*", "*credential*", "installation_id", "jetski_state.pbtxt", "cli.log",
        "last_check.timestamp", "log", "*.db-wal", "*.db-shm", "*.tmp", "*.own-*",
    )),
)
_QUOTA_ROW = "Limit Remaining"
_ASKS_TO_SIGN_IN = "please sign in to view account usage"
_LOCK_WAIT = 10.0
# agy 看到任一個 SSH 變數就把登入存成檔案(composite_token_storage: SSH session detected)
_SSH_SESSION = {"SSH_CONNECTION": "127.0.0.1 0 127.0.0.1 22"}


class AccountError(RuntimeError):
    """An account cannot be set up, found or told apart."""


@dataclass(frozen=True)
class Account:
    name: str
    home: Path
    original: bool    # the one that uses the real home directory
    default: bool     # the one a plain `agy` means


def accounts() -> list[Account]:
    """This machine's accounts, the original first; empty when only one is in use."""
    try:
        return _parse(config.load_config().get(CONFIG_KEY))
    except config.ConfigError:
        return []


def _parse(raw: object) -> list[Account]:
    if not isinstance(raw, dict):
        return []
    original, added, default = raw.get("original"), raw.get("added"), raw.get("default")
    if not isinstance(added, list) or not added:
        return []
    names = [original, *added]
    if not all(isinstance(name, str) and _NAME.fullmatch(name) for name in names) or default not in names:
        return []
    return [
        Account(name, paths.HOME if name == original else _added_home(name), name == original, name == default)
        for name in names
    ]


def _added_home(name: str) -> Path:
    return paths.HOME / f".agy-{name}"


def find(name: str) -> Account:
    known = accounts()
    for account in known:
        if account.name == name:
            return account
    listed = "、".join(account.name for account in known)
    raise AccountError(f"沒有叫 {name} 的 Antigravity 帳號" + (f"(可用:{listed})" if listed else ",這台只有一個帳號"))


def launch_env(home: "str | Path") -> dict[str, str]:
    """What makes agy use this home and, for an added account, a sign-in of its own."""
    if Path(home) == paths.HOME:
        return {"HOME": str(home)}
    return {"HOME": str(home), **({"USERPROFILE": str(home)} if os.name == "nt" else {}), **_SSH_SESSION}


def own_env(account: Account) -> dict[str, str]:
    """This process's environment, for running agy as this account."""
    return {**os.environ, **launch_env(account.home)}


def process_env(environ: dict[str, str]) -> dict[str, str]:
    """The part of a running agy's environment that names its account; {} when there is only one."""
    home = environ.get("HOME", "")
    return {"HOME": home} if home and any(str(account.home) == home for account in accounts()) else {}


def flags(home: str) -> list[str]:
    """Options an account needs: a shared agy server belongs to whichever account started it."""
    return [] if not home or Path(home) == paths.HOME else ["--no-server"]


def shell_argv(home: str, *args: str) -> list[str]:
    """agy as this account, for typing into a shell where a plain `agy` means the default one."""
    if not home:
        return ["agy", *args]
    return [*(f"{name}={value}" for name, value in launch_env(home).items()), "command", "agy", *flags(home), *args]


# ─── an added account's home ──────────────────────────────────


def ensure(home: str) -> None:
    """Raise unless agy may be started in this home as the account it belongs to."""
    account = next((found for found in accounts() if str(found.home) == home), None)
    if account is None:
        raise AccountError("分不出這是哪一個 Antigravity 帳號")
    if not account.original:
        require_separate_sign_in()
        for note in prepare(account):
            from .shared_hooks import _log

            _log("agy-accounts", note)


def prepare(account: Account) -> list[str]:
    """Bring the links of an added account up to date; returns what a person should know."""
    if account.original:
        return []
    deadline = time.monotonic() + _LOCK_WAIT
    while True:
        # 兩格同時啟動時一個一個來:一起搬同一個檔會把備份蓋掉
        with exclusive_lock(".acg-agy-accounts.lock") as acquired:
            if acquired:
                return _prepare(account)
        if time.monotonic() > deadline:
            raise AccountError("另一個 acg 正在整理 Antigravity 帳號,請再試一次")
        time.sleep(0.1)


def _prepare(account: Account) -> list[str]:
    home, notes = account.home, []
    for folder in ("", ".config", ".gemini", _CLI):
        own = home / folder
        # 這幾層要是帳號自己的資料夾:其中一層是連結的話,登入檔就跟原本的帳號是同一份
        own.mkdir(parents=True, exist_ok=True, mode=0o700)
        expected = Path(os.path.realpath(paths.HOME), home.name, folder)
        if own.is_symlink() or os.path.normcase(os.path.realpath(own)) != os.path.normcase(expected):
            raise AccountError(f"{own} 是連結,沒有動它")
    marker = home / AGY_ACCOUNT_MARKER
    if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != str(paths.HOME):
        marker.write_text(f"{paths.HOME}\n", encoding="utf-8")
    for folder, own in _OWN:
        source = paths.HOME / folder
        if not source.is_dir():
            continue
        for entry in sorted(source.iterdir()):
            if not folder and os.name == "nt" and not entry.name.startswith("."):
                continue    # Windows 家目錄裡有讀不到的舊式連結和登錄檔;工具的設定都是點開頭的
            if not any(fnmatch(entry.name, pattern) for pattern in own):
                notes += _link(entry, home / folder / entry.name)
    return notes


def _link(source: Path, link: Path) -> list[str]:
    notes = []
    if link.is_symlink():
        if os.readlink(link) == str(source):
            return []
        link.unlink()
    elif link.exists():
        # agy 存檔時可能把連結換成一般檔案,兩個帳號的設定就此分開:留備份、說一聲再接回
        stamp = f"{link.name}.own-{datetime.now():%Y%m%d%H%M%S}"
        kept = next(
            path for path in (link.with_name(f"{stamp}{'-' * bool(n)}{n or ''}") for n in itertools.count())
            if not os.path.lexists(path)
        )
        os.replace(link, kept)
        notes.append(f"{link} 已經不是共用的連結;原檔留在 {kept},已重新接回共用的那份")
    with contextlib.suppress(FileExistsError):    # 同時開兩格時,另一格剛接好
        link.symlink_to(source, target_is_directory=source.is_dir())
    return notes


def run_prepare(args: list[str]) -> int:
    """`acg __agy-prepare <name>`, run by the shell function; agy only starts when it succeeds."""
    import sys

    try:
        account = find(args[0] if args else "")
        if len(args) > 1 and args[1] != str(account.home):
            # 開著的終端機還留著改名前的函式:照它啟動會是另一個帳號
            raise AccountError(f"{account.name} 的設定改過了;請開新的終端機再執行 agy {account.name}")
        require_separate_sign_in()
        for note in prepare(account):
            print(f"acg:{note}", file=sys.stderr)
    except (AccountError, OSError) as exc:
        print(f"acg:{exc}", file=sys.stderr)
        return 1
    return 0


# ─── setting it up ────────────────────────────────────────────


def usage(home: Path, *, timeout: float = 40.0) -> tuple[bool, str]:
    """(signed in, quota rows or the reason) of the account in this home."""
    from .keepalive_settings import tool_binary

    try:
        done = subprocess.run(
            [tool_binary("agy"), "--no-server", "usage"], env={**os.environ, **launch_env(home)},
            capture_output=True, text=True, **UTF8, stdin=subprocess.DEVNULL, timeout=timeout, check=False,
            creationflags=no_window(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AccountError(f"agy 跑不起來:{exc}") from exc
    rows = [line for line in done.stdout.splitlines() if _QUOTA_ROW in line]
    if rows:
        return True, "\n".join(rows)
    said = f"{done.stdout}\n{done.stderr}"
    if _ASKS_TO_SIGN_IN in said.lower():
        return False, "還沒登入"
    raise AccountError(f"看不懂 agy usage 的回答:{' '.join(said.split())[:200] or f'exit {done.returncode}'}")


def _binary_mark() -> str:
    """This agy, told apart from the one before or after an update."""
    from .keepalive_settings import tool_binary

    found = shutil.which(tool_binary("agy"))
    if not found:
        raise AccountError("找不到 agy")
    stat = os.stat(found)
    return f"{os.path.realpath(found)} {stat.st_size} {stat.st_mtime_ns} {stat.st_ino} {stat.st_ctime_ns}"


def require_separate_sign_in() -> None:
    """Raise unless this agy keeps an added account's sign-in apart; tried once per agy version."""
    mark, checked = _binary_mark(), state_dir() / "agy-accounts-checked"
    try:
        if checked.read_text(encoding="utf-8").strip() == mark:
            return
    except OSError:
        pass
    with tempfile.TemporaryDirectory(prefix="acg-agy-", ignore_cleanup_errors=True) as empty:
        signed_in, _ = usage(Path(empty))
    if signed_in:
        raise AccountError(
            "這版 agy 把登入存在整台機器共用的地方,換資料夾分不出第二個帳號;為了不用錯帳號,沒有啟動"
        )
    checked.parent.mkdir(parents=True, exist_ok=True)
    checked.write_text(f"{mark}\n", encoding="utf-8")


def setup(original: str, added: list[str], default: str = "") -> list[str]:
    """Name this machine's accounts, build the added homes and install the shell function."""
    names = [original, *added]
    for name in names:
        if not _NAME.fullmatch(name):
            raise AccountError(f"帳號名稱只能用小寫英文、數字和 -,最多 16 個字:{name}")
        if name in _SUBCOMMANDS:
            raise AccountError(f"{name} 是 agy 自己的子指令,不能當帳號名稱")
    if not added or len(set(names)) != len(names):
        raise AccountError("至少要多一個帳號,名稱不能重複")
    default = default or original
    if default not in names:
        raise AccountError(f"預設帳號 {default} 不在名單裡")
    wanted = {"original": original, "added": added, "default": default}
    known = {account.name: account.home for account in accounts()}
    planned = _parse(wanted)
    if moved := [account.name for account in planned if known.get(account.name, account.home) != account.home]:
        raise AccountError(
            f"{'、'.join(moved)} 會換成另一個帳號,開著的終端機還會照舊的對應啟動;"
            "先執行 acg agents agy-accounts remove,關掉用到 agy 的終端機,再重新設定"
        )
    require_separate_sign_in()
    for path in _block_files():
        # 寫不進去的啟動檔先擋下來,不要設定到一半
        _check_block(path)
    lines = []
    for account in planned:
        lines += prepare(account)
    config.save_value(CONFIG_KEY, wanted)
    for path, changed in install_blocks():
        lines.append(f"{path}:agy 函式{'已寫入,開新的終端機後生效' if changed else '已經是最新的'}")
    return lines


def remove() -> list[str]:
    """Back to one account: drop the names and the shell function, keep the homes and their sign-ins."""
    known = accounts()
    if not known:
        return ["這台本來就只有一個 Antigravity 帳號"]
    files = [*shell_block.startup_files(), *shell_block.powershell_profiles()]
    for path in files:
        _check_block(path)
    lines = [f"{path}:已拿掉 agy 函式" for path in files if shell_block.drop(path, BLOCK_BEGIN, BLOCK_END)]
    config.save_value(CONFIG_KEY, None)
    kept = "、".join(str(account.home) for account in known if not account.original)
    return [*lines, f"登入還留在 {kept},不要了再自己刪(裡面其他都是連結)"]


def _powershell_block() -> str:
    """`block` for PowerShell, where a function cannot set variables for one command only."""
    def quoted(text: object) -> str:
        return "'" + str(text).replace("'", "''") + "'"

    known = accounts()
    default = next(account.name for account in known if account.default)
    cases = []
    for account in known:
        if account.original:
            cases.append(f"    {quoted(account.name)} {{ & $exe @rest }}")
            continue
        names = launch_env(account.home)
        save = "; ".join(f"$old{i} = $env:{name}" for i, name in enumerate(names))
        put = "; ".join(f"$env:{name} = {quoted(value)}" for name, value in names.items())
        back = "; ".join(f"$env:{name} = $old{i}" for i, name in enumerate(names))
        launch = " ".join(["& $exe", *flags(str(account.home)), "@rest"])
        cases.append(
            f"    {quoted(account.name)} {{\n"
            f"      & {quoted(paths.HOME / '.local' / 'bin' / 'acg.exe')} __agy-prepare {account.name} "
            f"{quoted(account.home)}\n"
            "      if ($LASTEXITCODE -ne 0) { return }\n"
            f"      {save}\n"
            f"      try {{ {put}; {launch} }} finally {{ {back} }}\n"
            "    }"
        )
    listed = ", ".join(quoted(account.name) for account in known)
    return "\n".join([
        BLOCK_BEGIN,
        "# Written by acg agents agy-accounts setup; run it again to change this block.",
        "function agy {",
        f"  $account = {quoted(default)}; $rest = @($args)",
        f"  if ($rest.Count -gt 0 -and @({listed}) -ccontains $rest[0]) {{",
        "    $account = $rest[0]; $rest = @($rest | Select-Object -Skip 1)",
        "  }",
        "  $exe = (Get-Command agy -CommandType Application | Select-Object -First 1).Source",
        "  switch -CaseSensitive ($account) {",
        *cases,
        "  }",
        "}",
        BLOCK_END,
    ])


def _posix_env(home: Path) -> str:
    return " ".join(f"{name}={shlex.quote(value)}" for name, value in launch_env(home).items())


def block() -> str:
    """The `agy [account]` shell function."""
    known = accounts()
    names = "|".join(account.name for account in known)
    default = next(account.name for account in known if account.default)
    cases = []
    for account in known:
        launch = shlex.join(["agy", *flags(str(account.home))])
        ready = "" if account.original else (
            f"command acg __agy-prepare {account.name} {shlex.quote(str(account.home))} && "
        )
        # Windows 上原本的帳號照平常的環境跑;別處寫明 HOME,從另一個帳號開的 shell 裡也換得回來
        env = "" if account.original and os.name == "nt" else f"{_posix_env(account.home)} "
        cases.append(f'    {account.name}) {ready}{env}command {launch} "$@" ;;')
    return "\n".join([
        BLOCK_BEGIN,
        "# Written by acg agents agy-accounts setup; run it again to change this block.",
        "agy() {",
        f"  local account={default}",
        f'  case "${{1:-}}" in {names}) account=$1; shift ;; esac',
        '  case "$account" in',
        *cases,
        "  esac",
        "}",
        BLOCK_END,
    ])


def _write_block(path: Path) -> bool:
    text = _powershell_block() if path.suffix == ".ps1" else block()
    try:
        return shell_block.write(path, BLOCK_BEGIN, BLOCK_END, text)
    except ValueError as exc:
        raise AccountError(str(exc)) from exc


def _block_files() -> list[Path]:
    return [shell_block.posix_rc(), *shell_block.powershell_profiles()]


def _check_block(path: Path) -> None:
    try:
        shell_block.check(path, BLOCK_BEGIN, BLOCK_END)
    except ValueError as exc:
        raise AccountError(str(exc)) from exc


def install_blocks() -> list[tuple[Path, bool]]:
    """The function in the login shell's startup file, and on Windows in PowerShell's too."""
    return [(path, _write_block(path)) for path in _block_files()]


def refresh() -> list[str]:
    """After apply or update: the function and the links as this version makes them."""
    known = accounts()
    if not known:
        return []
    notes = []
    for path in [*shell_block.startup_files(), *shell_block.powershell_profiles()]:
        try:
            if BLOCK_BEGIN.encode() in path.read_bytes() and _write_block(path):
                notes.append(f"{path}:agy 函式已更新")
        except FileNotFoundError:
            continue
        except (OSError, AccountError) as exc:
            notes.append(f"{path}:agy 函式沒有更新({exc})")
    for account in known:
        try:
            notes += prepare(account)
        except (OSError, AccountError) as exc:
            notes.append(str(exc))
    return notes


def describe() -> str:
    """Each account with its quota, for people."""
    known = accounts()
    if not known:
        return "這台只有一個 Antigravity 帳號;要加第二個:acg agents agy-accounts setup --original <名稱> --add <名稱>"
    lines = []
    for account in known:
        marks = "、".join(text for on, text in ((account.default, "預設"), (account.original, "原本的家目錄")) if on)
        lines.append(f"{account.name}  {account.home}{f'  ({marks})' if marks else ''}")
        try:
            lines += [f"    {row}" for row in usage(account.home)[1].splitlines()]
        except AccountError as exc:
            lines.append(f"    {exc}")
    return "\n".join(lines)
