"""Daily update of acg and the AI CLIs: every tool asked, failures remembered."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from ai_config import autoupdate, locking, memory_hooks, paths
from ai_config.commands.autoupdate import run_autoupdate
from ai_config.gui_api import GuiApi


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(paths, "scheduled_command", lambda: ["acg"])
    monkeypatch.setattr(locking, "BACKUP_BASE", tmp_path / "backup")
    return tmp_path


class FakeTools:
    """Each tool reports a version and moves to the next one when told to update."""

    def __init__(self, versions: dict, failing: "dict | None" = None, herdr_running: int = 0) -> None:
        self.versions = dict(versions)
        self.failing = failing or {}
        self.herdr_running = herdr_running
        self.calls: list = []
        self.envs: dict = {}

    def binary(self, tool: str) -> "str | None":
        return f"/opt/{tool}/bin/{tool}" if tool in self.versions else None

    def run(self, argv: list, timeout: float = 0, extra_env: "dict | None" = None) -> "tuple[int, str]":
        name = Path(argv[0]).name
        self.calls.append([name, *argv[1:]])
        if argv[-1] == "update":
            self.envs[name] = extra_env
        if argv[1:3] == ["session", "list"]:
            sessions = [{"name": f"s{n}", "running": n < self.herdr_running} for n in range(3)]
            return 0, json.dumps({"sessions": sessions})
        if argv[-1] == "--version":
            return 0, f"{name} {self.versions[name][0]}\n"
        if name in self.failing:
            return 1, self.failing[name]
        self.versions[name] = self.versions[name][1:] or self.versions[name]
        return 0, "done\n"


@pytest.fixture
def tools(state: Path, monkeypatch: pytest.MonkeyPatch):
    def install(versions: dict, failing: "dict | None" = None, herdr_running: int = 0) -> FakeTools:
        fake = FakeTools(versions, failing, herdr_running)
        monkeypatch.setattr(autoupdate, "_binary", fake.binary)
        monkeypatch.setattr(autoupdate, "_herdr_binary", lambda: fake.binary("herdr"))
        monkeypatch.setattr(autoupdate, "_run", fake.run)
        monkeypatch.setattr(autoupdate, "_herdr_latest", lambda: "")
        return fake
    return install


def test_every_installed_tool_is_updated_and_acg_goes_last(tools) -> None:
    fake = tools({
        "claude": ["2.1.0", "2.1.1"], "agy": ["1.2.13", "1.2.14"],
        "acg": ["1.0.101"],
    })

    assert autoupdate.run() == 0

    updates = [call[0] for call in fake.calls if call[-1] == "update"]
    # 沒裝 codex 就不碰它;acg 最後,因為它更新 plugin 時要用到新的 claude
    assert updates == ["claude", "agy", "acg"]
    steps = autoupdate.last_run()["steps"]
    assert [(s.name, s.before, s.after, s.ok) for s in steps] == [
        ("claude", "2.1.0", "2.1.1", True),
        ("agy", "1.2.13", "1.2.14", True),
        ("acg", "1.0.101", "1.0.101", True),
    ]
    assert steps[0].line() == "✓ claude:2.1.0 → 2.1.1"
    assert steps[2].line() == "✓ acg:1.0.101 已是最新"


def test_nightly_keeps_the_remember_review_notice(monkeypatch) -> None:
    from ai_config.remember_hosts import CODEX_REVIEW_HINT

    monkeypatch.setattr(autoupdate, "_version", lambda argv: "1.0.101")
    monkeypatch.setattr(autoupdate, "_run", lambda *a, **k: (0, f"✓ updated\n⚠ {CODEX_REVIEW_HINT}\n"))

    step = autoupdate._update_acg()

    assert step.ok and step.warn and step.note == CODEX_REVIEW_HINT


def test_one_failure_does_not_stop_the_rest_and_says_why(tools) -> None:
    fake = tools(
        {"claude": ["2.1.0"], "codex": ["0.159.2", "0.160.0"], "acg": ["1.0.101"]},
        failing={"claude": "Checking for updates\nError: permission denied writing lock\nbye\n"},
    )

    assert autoupdate.run() == 1

    assert [c[0] for c in fake.calls if c[-1] == "update"] == ["claude", "codex", "acg"]
    when, failed = autoupdate.failures()
    assert when
    assert [(s.name, s.note) for s in failed] == [
        ("claude", "Error: permission denied writing lock"),
    ]


def test_a_clean_run_clears_the_failure(tools, monkeypatch: pytest.MonkeyPatch) -> None:
    tools({"claude": ["2.1.0"], "acg": ["1.0.101"]}, failing={"claude": "error: offline"})
    autoupdate.run()
    assert autoupdate.failures()[1]

    tools({"claude": ["2.1.0"], "acg": ["1.0.101"]})
    autoupdate.run()

    assert autoupdate.failures()[1] == []


def test_an_npm_codex_is_reported_not_updated(tools, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = tools({"codex": ["0.77.0"], "acg": ["1.0.101"]})
    monkeypatch.setattr(
        autoupdate, "_binary",
        lambda tool: "/usr/lib/node_modules/@openai/codex/bin/codex" if tool == "codex" else None,
    )

    assert autoupdate.run() == 0

    assert ["codex", "update"] not in fake.calls
    step = autoupdate.last_run()["steps"][0]
    assert step.name == "codex" and step.ok and "npm" in step.note
    # 沒失敗,但要有人處理:排程不算失敗,可是要提醒
    assert step.warn and step.line().startswith("⚠ codex:")
    assert [s.name for s in autoupdate.failures()[1]] == ["codex"]


@pytest.mark.parametrize("binary", [
    "/usr/lib/node_modules/@openai/codex/bin/codex.js",
    "C:/Users/me/AppData/Roaming/npm/codex.cmd",
])
def test_both_npm_layouts_are_recognized(binary: str) -> None:
    assert autoupdate._is_npm_install(binary)


def test_the_standalone_codex_is_not_mistaken_for_npm() -> None:
    assert not autoupdate._is_npm_install("/home/me/.codex/packages/standalone/releases/0.159.2/bin/codex")


def test_a_standalone_codex_updates_in_the_home_it_was_installed_into(
    tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / ".codex-work"
    real = home / "packages" / "standalone" / "releases" / "0.159.2" / "bin" / "codex"
    real.parent.mkdir(parents=True)
    real.write_text("")
    launcher = tmp_path / "bin" / "codex"
    launcher.parent.mkdir()
    try:
        launcher.symlink_to(real)
    except OSError:
        launcher = real  # Windows 沒有建 symlink 的權限時,直接用本體
    fake = tools({"codex": ["0.159.2", "0.159.3"], "acg": ["1.0.101"]})
    monkeypatch.setattr(autoupdate, "_binary", lambda tool: str(launcher) if tool == "codex" else None)

    assert autoupdate.run() == 0

    # 預設的 CODEX_HOME 底下沒有這份安裝,codex update 會說認不出安裝方式
    assert fake.envs["codex"] == {"CODEX_HOME": str(home.resolve())}
    assert autoupdate._codex_home("/usr/local/bin/codex") is None


def _release(releases: Path, version: str) -> Path:
    binary = releases / version / "bin" / "codex"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"x" * 1000)
    return binary


def _current(releases: Path, version: str) -> None:
    try:
        (releases.parent / "current").symlink_to(releases / version, target_is_directory=True)
    except OSError:
        pytest.skip("這台不能建 symlink")


def test_old_codex_releases_go_but_current_and_running_ones_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    releases = tmp_path / ".codex-work" / "packages" / "standalone" / "releases"
    _release(releases, "0.150.0")
    running = _release(releases, "0.156.0")
    _release(releases, "0.159.3")
    _current(releases, "0.159.3")
    (releases / "0.149.0.acg-old").mkdir()  # 上次搬開了沒刪完
    monkeypatch.setattr(autoupdate, "_running_executables", lambda: {running.resolve()})

    freed, kept = autoupdate._prune_codex_releases(tmp_path)

    # 開著好幾天的 session 還在用舊版;刪了它要叫起的 helper 就找不到
    assert sorted(p.name for p in releases.iterdir()) == ["0.156.0", "0.159.3"]
    assert (freed, kept) == (1000, 1)


def test_codex_releases_are_left_alone_when_in_doubt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    releases = tmp_path / ".codex" / "packages" / "app-server-daemon" / "releases"
    _release(releases, "0.150.0")
    _release(releases, "0.159.3")
    monkeypatch.setattr(autoupdate, "_running_executables", set)

    # 沒有 current:不知道哪一版在用,整個不碰
    assert autoupdate._prune_codex_releases(tmp_path) == (0, 0)
    _current(releases, "0.159.3")
    # 看不到有哪些行程在跑:也不碰
    monkeypatch.setattr(autoupdate, "_running_executables", lambda: None)
    assert autoupdate._prune_codex_releases(tmp_path) == (0, 0)
    assert len(list(releases.iterdir())) == 2


def test_an_npm_codex_still_gets_its_daemon_releases_pruned(
    tools, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools({"codex": ["0.156.1"], "acg": ["1.0.101"]})
    monkeypatch.setattr(
        autoupdate, "_binary",
        lambda tool: "/usr/lib/node_modules/@openai/codex/bin/codex" if tool == "codex" else None,
    )
    monkeypatch.setattr(autoupdate, "_prune_codex_releases", lambda: (850 * 2**20, 0))

    autoupdate.run()

    step = autoupdate.last_run()["steps"][0]
    assert step.name == "codex" and step.freed == 850 * 2**20 and "npm" in step.note


def test_executables_renamed_aside_are_removed(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "agy.exe"
    launcher.write_bytes(b"new")
    (bin_dir / "agy.exe.1790655676061196200.old").write_bytes(b"x" * 2048)
    (bin_dir / "agy.exe.old.1790655676").write_bytes(b"x" * 1024)
    (bin_dir / "claude.exe.old.123").write_bytes(b"other tool")
    (bin_dir / "agy.exe.settings").write_bytes(b"not a leftover")

    assert autoupdate._remove_replaced(str(launcher)) == (3072, 0)

    assert sorted(p.name for p in bin_dir.iterdir()) == [
        "agy.exe", "agy.exe.settings", "claude.exe.old.123",
    ]


def test_a_leftover_still_in_use_is_counted_not_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows: a running claude.exe holds its renamed image; the delete fails."""
    launcher = tmp_path / "claude.exe"
    launcher.write_bytes(b"new")
    held = tmp_path / "claude.exe.old.1790710458279.14456"
    held.write_bytes(b"x" * 4096)
    (tmp_path / "claude.exe.old.1789755128646").write_bytes(b"x" * 1024)
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == held:
            raise PermissionError("in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    assert autoupdate._remove_replaced(str(launcher)) == (1024, 1)
    assert held.exists()


def test_a_leftover_that_cannot_be_read_is_not_called_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = tmp_path / "agy"
    launcher.write_bytes(b"new")
    odd = tmp_path / "agy.1.old"
    odd.write_bytes(b"x")
    real_stat = Path.stat

    def stat(self, *args, **kwargs):
        if self == odd and not kwargs and not args:
            raise PermissionError("no access")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)

    assert autoupdate._remove_replaced(str(launcher)) == (0, 0)


def test_the_space_freed_is_reported_and_remembered(tools, monkeypatch: pytest.MonkeyPatch) -> None:
    tools({"agy": ["1.2.13", "1.2.14"], "acg": ["1.0.101"]})
    monkeypatch.setattr(autoupdate, "_remove_replaced", lambda binary: (200 * 2**20, 1))

    autoupdate.run()

    step = autoupdate.last_run()["steps"][0]
    assert step.freed == 200 * 2**20
    assert step.kept == 1
    assert step.line() == "✓ agy:1.2.13 → 1.2.14(清掉舊執行檔 200 MB)(1 個舊執行檔使用中,下次再清)"


def test_a_tool_that_hangs_is_a_failure_not_a_stall(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def hang(*args, **kwargs):
        raise autoupdate.subprocess.TimeoutExpired(args[0], 600)

    monkeypatch.setattr(autoupdate.subprocess, "run", hang)

    code, output = autoupdate._run(["claude", "update"])

    assert code != 0 and "600" in output


def test_a_second_run_while_one_is_going_does_nothing(
    tools, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    import contextlib

    fake = tools({"claude": ["2.1.0"], "acg": ["1.0.101"]})
    monkeypatch.setattr(
        locking, "exclusive_lock", lambda name: contextlib.nullcontext(False),
    )

    assert autoupdate.run() == 1

    assert fake.calls == []
    assert autoupdate.last_run() is None
    assert "正在進行" in capsys.readouterr().out


def test_status_lists_the_last_run(tools, capsys: pytest.CaptureFixture) -> None:
    tools({"claude": ["2.1.0"], "acg": ["1.0.101"]}, failing={"claude": "error: offline"})
    autoupdate.run()
    capsys.readouterr()

    assert run_autoupdate(["status"]) == 0

    output = capsys.readouterr().out
    assert "未啟用" in output
    assert "✗ claude:error: offline" in output
    assert "autoupdate run" in output


def test_an_unknown_action_is_refused(state: Path) -> None:
    assert run_autoupdate(["enable", "5", "extra"]) == 1
    assert run_autoupdate(["enable", "05:30"]) == 1
    assert run_autoupdate(["now"]) == 1


def test_a_new_session_hears_about_a_failed_update(
    tools, capsys: pytest.CaptureFixture,
) -> None:
    tools({"agy": ["1.2.13"], "acg": ["1.0.101"]}, failing={"agy": "Update failed: network"})
    autoupdate.run()
    capsys.readouterr()

    memory_hooks._announce_failed_autoupdate({"hook_event_name": "SessionStart"})
    memory_hooks._announce_failed_autoupdate({"hook_event_name": "UserPromptSubmit"})

    output = capsys.readouterr().out
    assert output.count("自動更新") == 1
    assert "agy:Update failed: network" in output


def test_a_new_session_hears_about_a_codex_that_cannot_update_itself(
    tools, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    tools({"codex": ["0.156.1"], "acg": ["1.0.101"]})
    monkeypatch.setattr(
        autoupdate, "_binary",
        lambda tool: "/usr/lib/node_modules/@openai/codex/bin/codex" if tool == "codex" else None,
    )
    assert autoupdate.run() == 0, "警告不讓排程算失敗"
    capsys.readouterr()

    memory_hooks._announce_failed_autoupdate({"hook_event_name": "SessionStart"})

    output = capsys.readouterr().out
    assert "需要處理" in output and "npm" in output


def test_the_desktop_app_toggles_it(monkeypatch: pytest.MonkeyPatch) -> None:
    enable = Mock(return_value=["已排定每天 06:00"])
    disable = Mock(return_value=["移除"])
    monkeypatch.setattr(autoupdate, "enable", enable)
    monkeypatch.setattr(autoupdate, "disable", disable)
    api = GuiApi()

    assert api.set_autoupdate(True)["output"] == "已排定每天 06:00"
    assert api.set_autoupdate(False)["code"] == 0
    assert api.set_autoupdate("yes")["error"] == "INVALID_ARGUMENT"
    restart = Mock(return_value=True)
    monkeypatch.setattr(autoupdate, "set_restart_sessions", restart)
    assert api.set_restart_sessions(True)["code"] == 0
    assert api.set_restart_sessions(False)["code"] == 0
    assert [call.args for call in restart.call_args_list] == [(True,), (False,)]
    assert api.set_restart_sessions("yes")["error"] == "INVALID_ARGUMENT"

    enable.assert_called_once_with()
    disable.assert_called_once_with()
    assert not api._lock.locked()


def test_herdr_is_updated_when_no_session_is_running(tools) -> None:
    fake = tools({"herdr": ["0.9.3", "0.9.4"], "acg": ["1.0.122"]})

    assert autoupdate.run() == 0

    updates = [call[0] for call in fake.calls if call[-1] == "update"]
    assert updates == ["herdr", "acg"]
    assert autoupdate.last_run()["steps"][0].line() == "✓ herdr:0.9.3 → 0.9.4"


def test_herdr_waits_for_a_person_while_a_session_runs(tools, monkeypatch: pytest.MonkeyPatch) -> None:
    # herdr update 會重開 server,把窗格裡的 agent 一起中斷
    fake = tools({"herdr": ["0.9.3", "0.9.4"], "acg": ["1.0.122"]}, herdr_running=1)
    monkeypatch.setattr(autoupdate, "_herdr_latest", lambda: "0.9.4")

    assert autoupdate.run() == 0

    assert ["herdr", "update"] not in fake.calls
    herdr = autoupdate.last_run()["steps"][0]
    assert herdr.warn and herdr.ok
    assert "0.9.4" in herdr.note and "herdr update" in herdr.note
    assert autoupdate.failures()[1] == [herdr]


@pytest.mark.parametrize("latest", ["0.9.3", "0.9.2", ""])
def test_a_running_herdr_with_nothing_newer_is_not_reported(
    tools, monkeypatch: pytest.MonkeyPatch, latest: str,
) -> None:
    fake = tools({"herdr": ["0.9.3"], "acg": ["1.0.122"]}, herdr_running=2)
    monkeypatch.setattr(autoupdate, "_herdr_latest", lambda: latest)

    assert autoupdate.run() == 0

    assert ["herdr", "update"] not in fake.calls
    assert autoupdate.failures()[1] == []


def test_a_herdr_from_a_package_manager_is_left_to_it(
    state: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(autoupdate, "_herdr_binary", lambda: "/opt/homebrew/Cellar/herdr/0.9.3/bin/herdr")
    calls: list = []
    monkeypatch.setattr(autoupdate, "_run", lambda argv, **_k: (calls.append(argv), (0, "herdr 0.9.3"))[1])

    step = autoupdate._update_herdr()

    assert step.ok and not step.warn and "套件管理員" in step.note
    assert calls == [["/opt/homebrew/Cellar/herdr/0.9.3/bin/herdr", "--version"]]


def test_herdr_is_never_installed(tools) -> None:
    fake = tools({"acg": ["1.0.122"]})

    assert autoupdate.run() == 0

    assert [s.name for s in autoupdate.last_run()["steps"]] == ["acg"]
    assert not any(call[0] == "herdr" for call in fake.calls)


def test_herdr_update_refreshes_integrations_when_upgraded(
    tools, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import herdr

    refreshed: list[str] = []
    monkeypatch.setattr(
        herdr, "refresh_integrations",
        lambda binary=None: (refreshed.append(str(binary)), (2, True))[1],
    )

    tools({"herdr": ["0.9.3", "0.9.4"], "acg": ["1.0.122"]})
    assert autoupdate.run() == 0
    assert refreshed == ["/opt/herdr/bin/herdr"]
    step = autoupdate.last_run()["steps"][0]
    assert step.ok and not step.warn
    assert "0.9.3 → 0.9.4" in step.line()
    assert "2" in step.line()

    # Already up to date -> no refresh
    refreshed.clear()
    tools({"herdr": ["0.9.4"], "acg": ["1.0.122"]})
    assert autoupdate.run() == 0
    assert refreshed == []

    # Integration refresh failure -> marked as warning (needs attention)
    monkeypatch.setattr(herdr, "refresh_integrations", lambda binary=None: (1, False))
    tools({"herdr": ["0.9.4", "0.9.5"], "acg": ["1.0.122"]})
    assert autoupdate.run() == 0
    step = autoupdate.last_run()["steps"][0]
    assert step.ok and step.warn
    assert step in autoupdate.failures()[1]
