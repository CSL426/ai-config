"""Make the in-repo ai_config package importable regardless of whether (or
how) ai-config is installed — tests must not depend on a pip/pipx install."""

import atexit
import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# 不吃這台的全域 git 設定:2027-01-02 量到測試裡上千次 commit 都跑了使用者自己的 pre-commit 掃描,
# 每次 170 毫秒。別人的 hook 或簽章設定也會讓測試在某些機器上才壞
_GIT_CONFIG = Path(tempfile.mkdtemp(prefix="acg-tests-git-")) / "gitconfig"
_GIT_CONFIG.write_text("", encoding="utf-8")
os.environ["GIT_CONFIG_GLOBAL"] = str(_GIT_CONFIG)
atexit.register(shutil.rmtree, _GIT_CONFIG.parent, ignore_errors=True)

# 在任何 fixture 改 HOME 或 SCRIPT_DIR 之前就記下真的位置
_REAL_SETTINGS = (
    Path(os.environ.get("HOME", str(Path.home()))) / ".claude" / "settings.json"
)


def _real_data_git_config() -> Path:
    from ai_config import paths

    return paths.SCRIPT_DIR / ".git" / "config"


_REAL_HOME = Path(os.environ.get("HOME", str(Path.home())))
# acg msg 的區塊在 apply/update 時會重寫;測試寫到真的 shell 設定檔就要變紅
_GUARDED = (
    _REAL_SETTINGS, _real_data_git_config(), _REAL_HOME / ".bashrc", _REAL_HOME / ".zshrc",
)


def _real_data_tools() -> "tuple[Path, ...]":
    """資料庫裡各工具的設定;memory/ 是活的共用記憶,測試期間本來就會變。"""
    from ai_config import paths

    return tuple(paths.SCRIPT_DIR / name for name in ("claude", "codex", "agy", "herdr"))


_GUARDED += _real_data_tools()


# 2026-12-29:一個測試只換掉 paths 裡的路徑,漏了工具模組 import 進去的那份,
# apply 就把真的 ~/.agents/skills 清到只剩兩個假技能。事後比對救不回檔案,所以動手前就擋
_NEVER_WRITTEN = tuple(str(_REAL_HOME / name) for name in (
    ".agents/skills", ".gemini/config/skills", ".codex/skills", ".claude/skills",
    ".claude/agents", ".claude/commands", ".claude/rules", ".gemini/config/rules",
))
_WRITES = {
    "os.mkdir": 1, "os.remove": 1, "os.rmdir": 1, "os.rename": 2, "os.symlink": 2, "os.link": 2,
    "shutil.rmtree": 1, "shutil.move": 2,
}


def _refuse_real_deployments(event: str, args: tuple) -> None:
    if event == "open":
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        targets = args[:1] if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) else ()
    else:
        targets = args[:_WRITES.get(event, 0)]
    for target in targets:
        if not isinstance(target, (str, bytes, os.PathLike)):
            continue
        name = os.path.abspath(os.fsdecode(target))
        if any(name == root or name.startswith(root + os.sep) for root in _NEVER_WRITTEN):
            raise RuntimeError(f"測試要寫進這台真的設定:{name}({event})")


sys.addaudithook(_refuse_real_deployments)


def _tree_fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            digest.update(f"{path.relative_to(root).as_posix()}\0{os.readlink(path)}".encode())
        elif path.is_file():
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _settings_fingerprint() -> "tuple[str | None, ...]":
    prints = []
    for path in _GUARDED:
        if path.is_dir():
            prints.append(_tree_fingerprint(path))
            continue
        try:
            prints.append(hashlib.sha256(path.read_bytes()).hexdigest())
        except OSError:
            prints.append(None)
    return tuple(prints)


def pytest_collection_modifyitems(config: pytest.Config, items: "list[pytest.Item]") -> None:
    """Run one part of a long file; scripts/ci_tests.py starts the other parts beside it."""
    # 拿掉它:有些測試會再開一個 pytest,那一個要跑完整的
    part = os.environ.pop("ACG_TEST_PART", "")
    if part:
        index, count = (int(number) for number in part.split("/"))
        items[:] = items[index - 1::count]


def pytest_sessionstart(session: pytest.Session) -> None:
    session.config.stash[_SETTINGS_KEY] = _settings_fingerprint()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the run if it rewrote this machine's real settings or data repo.

    The fixtures below redirect the modules they know about, but a module
    that binds CLAUDE_HOME at import, or a subprocess that inherits HOME,
    slips past them. On 2026-09-24 that pointed every hook at a pytest
    temp directory, and on 2026-09-27 a refresh bound the real data
    repository's credential helper to one; neither failed a test. This
    turns both into a red run.
    """
    before = session.config.stash.get(_SETTINGS_KEY, ())
    changed = [
        path for path, old, new in zip(_GUARDED, before, _settings_fingerprint(), strict=False)
        if old != new
    ]
    if not changed:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    for path in changed:
        message = (
            f"this test run changed the real {path}; "
            "a test is writing outside its temporary home"
        )
        if reporter is not None:
            reporter.write_line(f"ERROR: {message}", red=True, bold=True)
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


_SETTINGS_KEY = pytest.StashKey["tuple[str | None, ...]"]()


@pytest.fixture(autouse=True)
def _shell_block_stays_out_of_the_real_rc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """apply and update rewrite the acg msg block in the shell's startup file."""
    from ai_config import messaging

    monkeypatch.setattr(messaging, "rc_path", lambda: tmp_path / "shell-rc")
    monkeypatch.setattr(messaging, "rc_paths", lambda: [tmp_path / "shell-rc"])


@pytest.fixture(autouse=True)
def _one_agy_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A machine with several Antigravity accounts must not change what the tests see."""
    from ai_config import agy_accounts, shell_block

    monkeypatch.setattr(agy_accounts.config, "load_config", _without_agy_accounts(agy_accounts.config.load_config))
    monkeypatch.setattr(shell_block, "posix_rc", lambda: tmp_path / "shell-rc")
    monkeypatch.setattr(shell_block, "startup_files", lambda: [tmp_path / "shell-rc"])
    monkeypatch.setattr(shell_block, "powershell_profiles", list)


def _without_agy_accounts(real):
    from ai_config import config

    machine = config.config_path()

    def load(path: "Path | None" = None) -> dict:
        found = real(path)
        if (path or config.config_path()) == machine:
            found.pop("agy_accounts", None)
        return found

    return load


@pytest.fixture(autouse=True)
def _shared_table_stays_out_of_the_real_notebook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every test reads and writes a throwaway schedule table.

    A test that called enable() without its own fixture once rewrote this
    machine's real slot (04:10 -> 04:00) and the change rode into the next
    push. Redirecting here means forgetting to patch cannot reach ~/.
    """
    from ai_config import schedule_table

    monkeypatch.setattr(schedule_table, "memory_dir", lambda: tmp_path / "table-memory")
    # patch 底層的 gethostname 而不是 host_name():host_name 自己也有測試要跑真的
    monkeypatch.setattr(schedule_table.socket, "gethostname", lambda: "test-host")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    # systemd timer 的 stamp 檔在這裡;重排時會去碰它
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data-home"))


@pytest.fixture(autouse=True)
def _entrypoint_name_does_not_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    """console_main and standalone_main write the name into os.environ.

    A test calling them in-process left "acg" behind, and every later
    subprocess test then printed acg where it expected ./ai-config.sh.
    """
    # setenv first so undo restores the variable to absent, not to ""
    monkeypatch.setenv("AI_CONFIG_ENTRYPOINT", "")
    monkeypatch.delenv("AI_CONFIG_ENTRYPOINT")


@pytest.fixture(autouse=True)
def _credential_binding_stays_out_of_the_data_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """apply and update re-point the data repository's credential helper.

    In a test that repository is paths.SCRIPT_DIR, which is this machine's
    real one unless the test moved it; re-binding there would rewrite its
    git config. Tests of the refresh itself put the real one back.
    """
    from ai_config import hooks

    monkeypatch.setattr(hooks, "_refresh_credential_binding", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hooks and timers point at ~/.local/bin/ai-config when it exists.

    On a machine with acg installed that made the written commands depend
    on the machine running the tests, not on the test.
    """
    monkeypatch.setenv("AI_CONFIG_BIN_DIR", str(tmp_path / "no-launcher-bin"))


@pytest.fixture(autouse=True)
def _claude_settings_stay_out_of_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing a test does in-process may write ~/.claude or its backups.

    A test of `update` reached the hook repair it now ends with, and
    rewrote this machine's real settings.json to point every hook at a
    pytest temp directory. Tests that need a Claude home set their own,
    which overrides this.
    """
    from ai_config import hooks, locking, memory_paths, paths
    from ai_config.commands import memory_lifecycle

    guard = tmp_path / "claude-home-guard"
    monkeypatch.setattr(memory_paths, "CLAUDE_HOME", guard)
    monkeypatch.setattr(hooks, "CLAUDE_HOME", guard)
    # 在呼叫時才從 paths 讀的模組(例如列出正在跑的 Claude session)
    monkeypatch.setattr(paths, "CLAUDE_HOME", guard)
    monkeypatch.setattr(locking, "BACKUP_BASE", tmp_path / "backup-guard")
    monkeypatch.setattr(memory_lifecycle, "BACKUP_BASE", tmp_path / "backup-guard")


@pytest.fixture(autouse=True)
def _browser_mode_never_waits_long(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that reaches the browser server by accident must not hang the run.

    Without a display the desktop app now serves a page instead of failing,
    and three tests written for the old behaviour sat for ten minutes each
    waiting for a browser that never came.
    """
    from ai_config import gui_server

    monkeypatch.setattr(gui_server, "IDLE_BEFORE_CLAIM", 5.0)


@pytest.fixture(autouse=True)
def _no_real_codex_pruning(tmp_path_factory, monkeypatch):
    """autoupdate 會真的刪 ~/.codex*/packages 底下的舊版;任何測試都指到空目錄。

    曾經有一次測試沒隔離,在開發機上真的刪掉 11 GB 的 codex 舊版。
    """
    from ai_config import autoupdate

    monkeypatch.setattr(autoupdate, "HOME", tmp_path_factory.mktemp("codex-home"))


@pytest.fixture(autouse=True)
def _shared_hooks_stay_out_of_the_real_notebook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apply projects shared hooks from paths.SCRIPT_DIR, this machine's data repository.

    A Claude settings merge test failed on a machine whose repository had
    a shared hook, and passed in CI, which has none. A test that points
    SCRIPT_DIR somewhere of its own still reads its own definitions.
    """
    from ai_config import paths, shared_hooks

    real = paths.SCRIPT_DIR
    empty = tmp_path / "no-shared-hooks"

    def definitions_dir() -> Path:
        if real == paths.SCRIPT_DIR:
            return empty
        return paths.SCRIPT_DIR / "claude" / "shared-hooks"

    monkeypatch.setattr(shared_hooks, "definitions_dir", definitions_dir)


@pytest.fixture(autouse=True)
def _no_real_keepalive_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one-shot codex wake reaches systemd-run or the Task Scheduler.

    Test homes use the same names as real ones (.codex-set, .codex-csl),
    so a stray call would stop or replace this machine's real wake units.
    Tests of the scheduling replace this with a recorder.
    """
    from ai_config import keepalive_scheduler

    def refuse(argv):
        raise AssertionError(f"a test reached the real scheduler: {argv}")

    monkeypatch.setattr(keepalive_scheduler, "_wake_command", refuse)


@pytest.fixture(autouse=True)
def _no_real_codex_app_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asking for reset coupons starts the real codex and calls its backend.

    Tests of the coupon recording replace this with their own reply.
    """
    from ai_config import keepalive_credits

    monkeypatch.setattr(keepalive_credits, "read_result", lambda home, timeout=0: None)


@pytest.fixture(autouse=True)
def _plugin_stays_out_of_real_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep acg plugin discovery and status reads out of this machine's real home."""
    from ai_config import claude_plugin

    monkeypatch.setattr(claude_plugin, "HOME", tmp_path / "plugin-home-guard")
    monkeypatch.delenv("CODEX_HOME", raising=False)


@pytest.fixture(scope="session")
def _path_without_host_herdr(tmp_path_factory: pytest.TempPathFactory) -> "str | None":
    """Compute a PATH with any host `herdr` hidden behind a symlink shadow directory."""
    path_value = os.environ.get("PATH", "")
    parts = path_value.split(os.pathsep) if path_value else []
    replaced = False
    base: Path | None = None
    for index, entry in enumerate(parts):
        if not entry:
            continue
        directory = Path(entry)
        if not any((directory / name).is_file() for name in ("herdr", "herdr.exe")):
            continue
        if base is None:
            base = tmp_path_factory.mktemp("no-herdr-bin")
        shadow = base / str(index)
        try:
            shadow.mkdir(exist_ok=True)
            for child in directory.iterdir():
                if child.name.lower() in ("herdr", "herdr.exe"):
                    continue
                (shadow / child.name).symlink_to(child)
            parts[index] = str(shadow)
            replaced = True
        except OSError:
            if not any(
                (directory / keep).exists()
                for keep in ("git", "git.exe", "python", "python.exe", "python3", "sh")
            ):
                parts[index] = ""
                replaced = True
    return os.pathsep.join(part for part in parts if part) if replaced else None


@pytest.fixture(autouse=True)
def _no_inherited_herdr_pane(
    _path_without_host_herdr: "str | None",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running pytest on a machine with herdr must not leak HERDR_* or host herdr into tests."""
    import shutil

    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    # self_pane() 也會從共用 app-server 繼承的對話 ID 找窗格。
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    monkeypatch.delenv("HERDR_BIN_PATH", raising=False)
    if _path_without_host_herdr is not None:
        monkeypatch.setenv("PATH", _path_without_host_herdr)
    assert shutil.which("herdr") is None or os.name == "nt"


@pytest.fixture(autouse=True)
def _gather_never_reaches_the_real_data_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """push gathers live configuration through the tool modules, not a push module.

    patch_push moved only the push modules, so one test gathered this machine's
    live ~/.claude into the real data repository on every run: stale files
    overwrote newer ones and newer skills were deleted (found 2026-12-18).
    Guarded where the writing happens, so every caller is covered. pytest.fail
    is not an Exception, so _init_tools cannot swallow it.
    """
    from ai_config import herdr, paths
    from ai_config.tools import agy, claude, codex

    real = paths.SCRIPT_DIR

    def guard(owner, name, destination):
        original = getattr(owner, name)

        def guarded(*args, **kwargs):
            if destination() == real:
                pytest.fail("a test would gather live config into the real data repository")
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, guarded)

    for module in (agy, claude, codex):
        guard(module, "init", lambda module=module: module.SCRIPT_DIR)
    guard(herdr, "gather", lambda: paths.SCRIPT_DIR)
