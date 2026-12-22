"""Behaviour tests for the self-update command."""

import io
import json
import re
import sys
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest
from test_apply_projection import run_ai_config
from test_commands import make_full_repo

# INVARIANT: ai_config must not be imported at module scope — pytest imports
# every test module during collection, and ai_config.paths freezes ENTRYPOINT
# from the environment at first import, which breaks
# test_console_main_usage_entrypoint. Import inside each test instead.



# 下面的 fixture 會換掉更新後的修復;測它本身的測試從這裡拿真正的實作
_ORIGINAL: dict = {}


@pytest.fixture(autouse=True)
def _no_plugin_update(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests fake subprocess.run for the binary; the later steps have their own tests."""
    from ai_config import remember_hosts
    from ai_config.commands import update

    _ORIGINAL.setdefault("refresh", update._refresh_after_update)
    monkeypatch.setattr(update, "_update_plugin", lambda: None)
    monkeypatch.setattr(update, "_refresh_after_update", lambda: None)
    monkeypatch.setattr(remember_hosts, "install_codex", lambda **kwargs: [])


def test_update_from_source_explains_and_fails(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)

    result = run_ai_config(repo_dir, home_dir, "update")

    assert result.returncode == 1
    combined = result.stdout + result.stderr
    assert "source" in combined
    assert "git pull" in combined


def test_update_from_source_delegates_to_standalone(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from ai_config.commands import update

    standalone = tmp_path / "bin" / "ai-config"
    standalone.parent.mkdir()
    standalone.write_bytes(b"\x7fELFstandalone\n")
    standalone.chmod(0o755)
    calls = {}

    class Completed:
        returncode = 0

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls["environment"] = kwargs["env"]
        return Completed()

    monkeypatch.setattr(update, "_standalone_candidate", lambda: standalone)
    monkeypatch.setattr(update.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.delenv("AI_CONFIG_UPDATE_DELEGATED", raising=False)

    assert update.run_update() == 0
    assert calls["command"] == [str(standalone), "update"]
    assert calls["environment"]["AI_CONFIG_UPDATE_DELEGATED"] == "1"
    assert "Delegating update" in capsys.readouterr().out


def test_delegated_source_update_does_not_recurse(
    monkeypatch,
    capsys,
) -> None:
    from ai_config.commands import update

    def fail_run(*_args, **_kwargs):
        raise AssertionError("delegated source update must not recurse")

    monkeypatch.setattr(update.subprocess, "run", fail_run)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setenv("AI_CONFIG_UPDATE_DELEGATED", "1")

    assert update.run_update() == 1
    assert "runs from source" in capsys.readouterr().err


def test_update_rejects_extra_arguments(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)

    result = run_ai_config(repo_dir, home_dir, "update", "claude")

    assert result.returncode == 1


def _fake_windows_run(monkeypatch, returncode: int = 0) -> dict:
    from ai_config.commands import update

    calls = {}

    class Completed:
        pass

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["kwargs"] = kwargs
        done = Completed()
        done.returncode = returncode
        done.stdout = "* Updated: C:\\bin\\ai-config.exe" if "stdout" in kwargs else None
        return done

    def no_popen(*_args, **_kwargs):
        raise AssertionError("更新不再交給背景行程")

    monkeypatch.setattr(update.subprocess, "run", fake_run)
    monkeypatch.setattr(update.subprocess, "Popen", no_popen)
    monkeypatch.setattr(update, "NATIVE_WINDOWS", True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    return calls


def test_windows_update_does_not_hand_powershell_7_module_paths_to_5_1(monkeypatch) -> None:
    """Started from PowerShell 7, 5.1 inherited its PSModulePath and lost Get-FileHash."""
    from ai_config.commands import update

    calls = _fake_windows_run(monkeypatch)
    monkeypatch.setenv("PSModulePath", r"C:\Program Files\PowerShell\7\Modules")
    monkeypatch.setattr(update, "current_version", lambda: "1.0.5")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")

    assert update.run_update() == 0
    assert "PSModulePath" not in set(calls["kwargs"]["env"])
    assert "PSMODULEPATH" not in {key.upper() for key in calls["kwargs"]["env"]}


def test_windows_update_runs_in_the_foreground(monkeypatch, capsys) -> None:
    from ai_config.commands import update

    calls = _fake_windows_run(monkeypatch)
    monkeypatch.setattr(update.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.5")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")

    assert update.run_update() == 0
    assert calls["cmd"][:5] == [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
    ]
    script = calls["cmd"][5]
    # 等待本行程結束才安裝,正是使用者看不到進度與結果的原因
    assert "Wait-Process" not in script
    assert "install.ps1" in script
    assert "Remove-Item" in script
    assert script.count("{") == script.count("}")
    # 安裝程式的輸出要直接出現在這個視窗
    assert "stdout" not in calls["kwargs"]
    assert "handed off" not in capsys.readouterr().out


def test_windows_update_from_the_desktop_app_hides_and_captures(
    monkeypatch, capsys,
) -> None:
    from ai_config.commands import update

    calls = _fake_windows_run(monkeypatch)
    monkeypatch.setattr(update.sys.stdout, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.5")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")

    assert update.run_update() == 0
    # 沒有主控台就不能繼承:會彈出黑色視窗,輸出也回不到 App
    assert calls["kwargs"]["stdout"] == update.subprocess.PIPE
    assert calls["kwargs"]["stdin"] == update.subprocess.DEVNULL
    assert "OutputEncoding" in calls["cmd"][5]


def test_windows_update_forwards_pinned_version(monkeypatch) -> None:
    from ai_config.commands import update

    calls = _fake_windows_run(monkeypatch)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.14")

    assert update.run_update("1.0.12") == 0
    assert "v1.0.12" in " ".join(calls["cmd"])


def test_windows_update_reports_installer_failure(monkeypatch, capsys) -> None:
    from ai_config.commands import update

    _fake_windows_run(monkeypatch, returncode=1)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.5")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")

    assert update.run_update() == 1
    assert "更新失敗" in capsys.readouterr().err


def test_windows_update_reports_missing_powershell(monkeypatch, capsys) -> None:
    from ai_config.commands import update

    _fake_windows_run(monkeypatch)

    def no_powershell(*_args, **_kwargs):
        raise OSError("PowerShell unavailable")

    monkeypatch.setattr(update.subprocess, "run", no_powershell)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.5")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")

    assert update.run_update() == 1
    assert "PowerShell unavailable" in capsys.readouterr().err


def test_replaced_binaries_are_removed_at_start(tmp_path, monkeypatch) -> None:
    from ai_config.commands import update

    exe = tmp_path / "ai-config.exe"
    exe.write_bytes(b"new")
    aside = tmp_path / "ai-config.exe.old-0123abcd"
    aside.write_bytes(b"old")
    unrelated = tmp_path / "acg.cmd"
    unrelated.write_text("@echo off")
    monkeypatch.setattr(update, "NATIVE_WINDOWS", True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))

    update.remove_replaced_binaries()

    assert not aside.exists()
    assert exe.exists() and unrelated.exists()


def test_update_frozen_installs_requested_version(monkeypatch) -> None:
    from ai_config.commands import update

    calls = {}

    class Completed:
        returncode = 0

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["env"] = kwargs.get("env")
        return Completed()

    monkeypatch.setattr(update.subprocess, "run", fake_run)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.13")
    monkeypatch.setattr(update, "NATIVE_WINDOWS", False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    assert update.run_update("1.0.11") == 0
    assert calls["env"]["AI_CONFIG_VERSION"] == "v1.0.11"


def test_update_frozen_pinned_version_skips_latest_lookup(monkeypatch) -> None:
    from ai_config.commands import update

    class Completed:
        returncode = 0

    def boom() -> str:
        raise AssertionError("must not query the latest release when pinned")

    monkeypatch.setattr(update.subprocess, "run", lambda cmd, **k: Completed())
    monkeypatch.setattr(update, "current_version", lambda: "1.0.13")
    monkeypatch.setattr(update, "_latest_release_version", boom)
    monkeypatch.setattr(update, "NATIVE_WINDOWS", False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    assert update.run_update("v1.0.11") == 0


def test_update_rejects_malformed_version(tmp_path: Path) -> None:
    repo_dir, home_dir = make_full_repo(tmp_path)

    result = run_ai_config(repo_dir, home_dir, "update", "not-a-version")

    assert result.returncode == 1


def test_update_frozen_runs_hosted_installer(monkeypatch) -> None:
    from ai_config.commands import update

    calls = {}

    class Completed:
        returncode = 0

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        return Completed()

    monkeypatch.setattr(update.subprocess, "run", fake_run)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.5")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")
    monkeypatch.setattr(update, "NATIVE_WINDOWS", False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    assert update.run_update() == 0
    command_text = " ".join(calls["cmd"])
    assert "install.sh" in command_text
    assert "CSL426/ai-config" in command_text


def test_update_frozen_honours_repository_override(monkeypatch) -> None:
    from ai_config.commands import update

    calls = {}

    class Completed:
        returncode = 0

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        return Completed()

    monkeypatch.setattr(update.subprocess, "run", fake_run)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.5")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")
    monkeypatch.setattr(update, "NATIVE_WINDOWS", False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("AI_CONFIG_TOOL_REPOSITORY", "someone/fork")

    assert update.run_update() == 0
    assert "someone/fork" in " ".join(calls["cmd"])


def test_update_frozen_skips_download_when_current(monkeypatch, capsys) -> None:
    from ai_config.commands import update

    def fail_run(cmd, **kwargs):
        raise AssertionError("current release must not download the installer")

    monkeypatch.setattr(update.subprocess, "run", fail_run)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.6")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    assert update.run_update() == 0
    assert "already up to date" in capsys.readouterr().out


def test_update_frozen_does_not_downgrade_newer_version(monkeypatch) -> None:
    from ai_config.commands import update

    def fail_run(cmd, **kwargs):
        raise AssertionError("newer release must not download the installer")

    monkeypatch.setattr(update.subprocess, "run", fail_run)
    monkeypatch.setattr(update, "current_version", lambda: "1.1.0")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    assert update.run_update() == 0


# ─── 被動更新提示 ─────────────────────────────────────────────


def test_update_check_refresh_writes_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_config.commands import update

    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setattr(update, "_latest_release_version", lambda: "9.9.9")

    assert update.run_update_check_refresh() == 0
    cache = update._read_update_check_cache()
    assert cache is not None
    assert cache["latest"] == "9.9.9"
    assert cache["checked_at"] > 0


def test_update_check_refresh_is_silent_on_network_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from ai_config.commands import update

    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))

    def boom() -> str:
        raise RuntimeError("offline")

    monkeypatch.setattr(update, "_latest_release_version", boom)
    assert update.run_update_check_refresh() == 0
    assert capsys.readouterr().out == ""
    assert update._read_update_check_cache() is None


def test_maybe_notify_update_prints_hint_and_respects_optout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    import json as json_mod
    import time

    from ai_config.commands import update

    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AI_CONFIG_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.0")
    spawned = []
    monkeypatch.setattr(update, "_spawn_update_check", lambda: spawned.append(1))
    # 提示現在會就地問要不要更新;這個測試看的是提示與背景刷新,不是那個回答
    monkeypatch.setattr(update, "confirm", lambda prompt, **kw: False)

    (tmp_path / "config.json").parent.mkdir(parents=True, exist_ok=True)
    update._update_check_cache_path().write_text(
        json_mod.dumps({"checked_at": int(time.time()), "latest": "2.0.0"}),
        encoding="utf-8",
    )

    update.maybe_notify_update()
    out = capsys.readouterr().out
    assert "2.0.0" in out
    assert spawned == []  # 快取仍新鮮,不派背景行程

    # 快取過期 → 派背景行程
    update._update_check_cache_path().write_text(
        json_mod.dumps({"checked_at": 0, "latest": "2.0.0"}), encoding="utf-8"
    )
    update.maybe_notify_update()
    assert spawned == [1]

    # 明確關閉 → 完全安靜
    monkeypatch.setenv("AI_CONFIG_NO_UPDATE_CHECK", "1")
    capsys.readouterr()
    update.maybe_notify_update()
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("content", [b"#!/usr/bin/python\n", b"#!/bin/sh\n"])
def test_update_does_not_delegate_to_python_or_shell_launcher(
    tmp_path, monkeypatch, content,
):
    from ai_config.commands import update

    candidate = tmp_path / "ai-config"
    candidate.write_bytes(content)
    candidate.chmod(0o755)
    monkeypatch.setattr(update, "_standalone_candidate", lambda: candidate)
    monkeypatch.delenv("AI_CONFIG_UPDATE_DELEGATED", raising=False)
    assert update._delegate_source_update() is None


@pytest.fixture
def uv_installation(tmp_path, monkeypatch):
    from ai_config.commands import update

    prefix = tmp_path / "tools/ai-config"
    prefix.mkdir(parents=True)
    module = prefix / "lib/site-packages/ai_config/commands/update.py"
    module.parent.mkdir(parents=True)
    module.touch()
    receipt = prefix / "uv-receipt.toml"
    receipt.write_text(
        '[tool]\nrequirements = [{ name = "ai-config", '
        'git = "https://github.com/CSL426/ai-config?rev=v1.0.39" }]\n'
        'entrypoints = [{ name = "acg", install-path = "'
        + (tmp_path / 'bin/acg').as_posix() + '" }]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(update, "__file__", str(module))
    monkeypatch.setattr(update.shutil, "which", lambda _: "uv")
    return prefix, receipt


def test_uv_receipt_recognizes_installed_package_but_not_checkout(
    uv_installation, tmp_path, monkeypatch,
):
    from ai_config.commands import update

    assert update._uv_installation()["prefix"] == uv_installation[0]
    monkeypatch.setattr(update, "__file__", str(tmp_path / "checkout/update.py"))
    assert update._uv_installation() is None


@pytest.mark.parametrize("current,latest,pin,expected", [
    ("1.0.39", "1.0.39", None, None),
    ("1.0.39", "1.0.40", None, "v1.0.40"),
    ("1.0.39", "1.0.40", "1.0.38", "v1.0.38"),
])
def test_uv_update_handles_current_newer_and_pinned_release(
    uv_installation, monkeypatch, current, latest, pin, expected,
):
    from ai_config.commands import update

    monkeypatch.setattr(update, "current_version", lambda: current)
    monkeypatch.setattr(update, "_latest_release_version", lambda: latest)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(update.subprocess, "run", run)
    assert update.run_update(pin) == 0
    if expected is None:
        assert not calls
    else:
        command, kwargs = calls.pop()
        assert command[:4] == ["uv", "tool", "install", "--reinstall"]
        assert command[-1].endswith("@" + expected)
        assert command[4:6] == ["--python", sys.executable]
        assert kwargs["env"]["UV_TOOL_DIR"] == str(uv_installation[0].parent)
        assert not calls


def test_uv_update_reports_install_failure(uv_installation, monkeypatch, capsys):
    from ai_config.commands import update

    monkeypatch.setattr(update, "current_version", lambda: "1.0.39")
    monkeypatch.setattr(update.subprocess, "run", lambda *a, **kw: type(
        "Result", (), {"returncode": 7},
    )())
    assert update.run_update("1.0.40") == 7
    assert "uv 更新失敗" in capsys.readouterr().err


def test_uv_update_refuses_foreign_source(uv_installation, monkeypatch):
    from ai_config.commands import update

    receipt = uv_installation[1]
    receipt.write_text(receipt.read_text().replace("CSL426", "other"))
    monkeypatch.setattr(update, "_latest_release_version", lambda: pytest.fail(
        "must not query releases for another installation source",
    ))
    assert update.run_update() == 1


def test_a_second_update_refuses_while_one_is_running(tmp_path, monkeypatch, capsys):
    """Two updates raced to write the same exe; it survived on luck alone.

    A user started one update, saw no progress bar, and ran it again. Both
    downloaded and both wrote the binary on PATH, and on Windows the loser
    of that race is a half-written executable.
    """
    from ai_config import locking
    from ai_config.commands import update

    monkeypatch.setattr(locking, "BACKUP_BASE", tmp_path)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.39")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.40")

    with update.update_lock():
        assert update.run_update() == 1

    assert "已經有一個更新" in capsys.readouterr().err


def test_the_standalone_an_update_hands_off_to_is_not_refused(tmp_path, monkeypatch, capsys):
    """Run from source, update holds the lock and hands off to the standalone.

    The standalone then took the same lock, found it held by its own
    parent, and refused: `acg update` from a checkout never updated.
    """
    from ai_config import locking
    from ai_config.commands import update

    monkeypatch.setattr(locking, "BACKUP_BASE", tmp_path)
    monkeypatch.setattr(update, "_run_update", lambda requested=None: 0)
    monkeypatch.setattr(update, "_update_plugin", lambda: None)
    monkeypatch.setattr(update, "_refresh_after_update", lambda: None)
    monkeypatch.setenv(update._DELEGATED_UPDATE, "1")

    with update.update_lock():
        assert update.run_update() == 0

    assert "已經有一個更新" not in capsys.readouterr().err


def test_the_update_lock_is_released_for_the_next_run(tmp_path, monkeypatch):
    """A refusal must not leave the lock held, or no update runs again."""
    from ai_config import locking
    from ai_config.commands import update

    monkeypatch.setattr(locking, "BACKUP_BASE", tmp_path)

    with update.update_lock():
        pass
    with update.update_lock():
        pass



def test_the_installed_version_updates_the_plugin_and_repairs_hooks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The running exe may be the old one; the installed one does the work.

    A onefile build reads its modules from its own path: 1.0.93's hook
    repair and 1.0.98's plugin update died importing after the swap with
    "Error -3 while decompressing data".
    """
    import subprocess

    from ai_config.commands import update

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[-1] == "__claude-plugin":
            return subprocess.CompletedProcess(argv, 1, "", "✗ claude failed\n")
        return subprocess.CompletedProcess(argv, 0, "ℹ 已補回 hook 的參數:memory-entry\n", "")

    monkeypatch.setattr(update, "scheduled_command", lambda: ["/bin/ai-config"])
    monkeypatch.setattr(update.subprocess, "run", run)

    update._finish_in_installed_version()

    assert calls == [["/bin/ai-config", "__claude-plugin"], ["/bin/ai-config", "__refresh-hooks"]]
    out = capsys.readouterr()
    # 新版印的訊息要轉給看著 update 的人,失敗也要說出來
    assert "已補回 hook 的參數" in out.out
    assert "claude failed" in out.out
    assert "/acg 沒有更新" in out.out + out.err


def test_a_frozen_update_leaves_the_last_steps_to_the_installer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The installer script comes from the target release and runs them there."""
    from ai_config.commands import update

    def in_process() -> None:
        raise AssertionError("a frozen update must not do this in its own process")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(update, "_run_update", lambda version: 0)
    monkeypatch.setattr(update, "_update_plugin", in_process)
    monkeypatch.setattr(update, "_refresh_after_update", in_process)

    assert update.run_update() == 0


def test_a_checkout_update_repairs_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config import hooks, remember_hosts

    seen = []
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(hooks, "refresh_all", lambda: seen.append(True))
    monkeypatch.setattr(
        remember_hosts, "install_codex", lambda *, installed_only: seen.append(installed_only) or [],
    )

    _ORIGINAL["refresh"]()

    assert seen == [True, True]


def test_the_hidden_refresh_command_runs_the_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import cli_dispatch, hooks, remember_hosts
    from ai_config.commands import update

    seen = []
    monkeypatch.setattr(hooks, "refresh_all", lambda: seen.append(True))
    monkeypatch.setattr(update, "_refresh_after_update", _ORIGINAL["refresh"])
    monkeypatch.setattr(
        remember_hosts, "install_codex", lambda *, installed_only: seen.append(installed_only) or [],
    )

    assert cli_dispatch.main(["__refresh-hooks"], lambda: None) == 0
    assert seen == [True, True]


def test_the_installer_comes_from_the_release_being_installed(monkeypatch) -> None:
    """The binary came from a release while the script came from main.

    An unreleased script change reached every install that way, and a
    downgrade ran today's script against an old binary.
    """
    from ai_config.commands import update

    seen = []

    class Completed:
        returncode = 0

    monkeypatch.setattr(update.subprocess, "run", lambda cmd, **k: seen.append(" ".join(cmd)) or Completed())
    monkeypatch.setattr(update, "current_version", lambda: "1.0.5")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")
    monkeypatch.setattr(update, "NATIVE_WINDOWS", False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    assert update.run_update() == 0
    assert "CSL426/ai-config/v1.0.6/install.sh" in seen[0]
    seen.clear()
    assert update.run_update("1.0.3") == 0
    assert "CSL426/ai-config/v1.0.3/install.sh" in seen[0]
    assert all("/main/" not in call for call in seen)


def test_the_windows_installer_comes_from_the_release_being_installed(monkeypatch) -> None:
    from ai_config.commands import update

    calls = _fake_windows_run(monkeypatch)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.5")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.6")

    assert update.run_update() == 0
    assert "CSL426/ai-config/v1.0.6/install.ps1" in calls["cmd"][5]


class _FakeResponse:
    def __init__(self, body: bytes = b"", url: str = "") -> None:
        self._body, self._url = io.BytesIO(body), url

    def __enter__(self) -> "_FakeResponse":  # noqa: PYI034
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self, *args: int) -> bytes:
        return self._body.read(*args)

    def geturl(self) -> str:
        return self._url


def _fake_github(monkeypatch: pytest.MonkeyPatch, *replies: object) -> list:
    """Each reply answers one request in order; an exception is raised."""
    from ai_config.commands import update

    queue, seen = list(replies), []

    def fake_urlopen(request: object, timeout: int) -> object:
        seen.append((request.full_url, timeout))
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(update, "urlopen", fake_urlopen)
    monkeypatch.setattr(update.time, "sleep", lambda seconds: None)
    return seen


@pytest.fixture(autouse=True)
def _channel_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Each test gets its own channel setting, never this machine's."""
    from ai_config import paths
    from ai_config.commands import update

    path = tmp_path / "update-channel"
    monkeypatch.setattr(update, "channel_path", lambda: path)
    monkeypatch.setattr(paths, "SCRIPT_DIR", tmp_path / "data")
    return path


def _synced(tmp_path: Path, text: str) -> Path:
    target = tmp_path / "data" / "claude" / "update-channel.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def test_the_channel_set_on_one_machine_is_written_to_the_data_repo(
    tmp_path: Path, _channel_file: Path,
) -> None:
    """2026-12-11: four machines, each set by hand; one machine fell behind on stable."""
    from ai_config.commands import update

    (tmp_path / "data" / "claude").mkdir(parents=True)

    assert update.set_update_channel("preview") is True

    synced = tmp_path / "data" / "claude" / "update-channel.json"
    assert json.loads(synced.read_text(encoding="utf-8")) == {"channel": "preview"}
    _channel_file.unlink()
    assert update.update_channel() == "preview"


def test_the_synced_channel_wins_over_this_machines_own(
    tmp_path: Path, _channel_file: Path,
) -> None:
    from ai_config.commands import update

    _channel_file.write_text("stable\n", encoding="utf-8")
    _synced(tmp_path, '{"channel": "preview"}\n')

    assert update.update_channel() == "preview"


@pytest.mark.parametrize("text", ["garbage", '{"channel": "nightly"}', "[]", '{"other": 1}'])
def test_an_unreadable_synced_channel_falls_back_to_this_machines_own(
    tmp_path: Path, _channel_file: Path, text: str,
) -> None:
    from ai_config.commands import update

    _channel_file.write_text("preview\n", encoding="utf-8")
    _synced(tmp_path, text)

    assert update.update_channel() == "preview"


def test_without_a_data_repo_the_channel_stays_on_this_machine(
    tmp_path: Path, _channel_file: Path,
) -> None:
    from ai_config.commands import update

    assert update.set_update_channel("preview") is False
    assert not (tmp_path / "data").exists()
    assert update.update_channel() == "preview"


_API_REPLY = b'{"tag_name": "v1.0.9"}'
_PAGE_URL = "https://github.com/CSL426/ai-config/releases/tag/v1.0.9"


def test_latest_version_comes_from_the_api_first(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config.commands import update

    seen = _fake_github(monkeypatch, _FakeResponse(_API_REPLY))

    assert update._latest_release_version() == "1.0.9"
    assert len(seen) == 1


def test_a_timed_out_check_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """One slow connection used to leave a machine on its old version every night."""
    from ai_config.commands import update

    seen = _fake_github(monkeypatch, URLError("timed out"), _FakeResponse(_API_REPLY))

    assert update._latest_release_version() == "1.0.9"
    assert [timeout for _, timeout in seen] == [15, 30]


def test_the_release_page_answers_when_the_api_will_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config.commands import update

    seen = _fake_github(
        monkeypatch, URLError("timed out"), TimeoutError("timed out"),
        _FakeResponse(url=_PAGE_URL),
    )

    assert update._latest_release_version() == "1.0.9"
    assert seen[-1][0] == "https://github.com/CSL426/ai-config/releases/latest"


def test_a_rate_limit_goes_straight_to_the_release_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config.commands import update

    limited = HTTPError("https://api.github.com", 403, "rate limited", None, None)
    seen = _fake_github(monkeypatch, limited, _FakeResponse(url=_PAGE_URL))

    assert update._latest_release_version() == "1.0.9"
    assert len(seen) == 2


def test_a_failed_check_says_what_failed_and_when(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config.commands import update

    _fake_github(
        monkeypatch, URLError("timed out"), URLError("timed out"), URLError("no route"),
    )

    with pytest.raises(RuntimeError) as caught:
        update._latest_release_version()

    assert "api.github.com" in str(caught.value)
    assert "no route" in str(caught.value)
    assert re.search(r"after \d+s at \d\d:\d\d", str(caught.value))


def test_a_bad_tag_from_the_api_is_not_retried_as_a_network_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version that does not parse is an answer; it must never be installed."""
    from ai_config.commands import update

    seen = _fake_github(monkeypatch, _FakeResponse(b'{"tag_name": "evil; rm -rf"}'))

    with pytest.raises(RuntimeError, match="invalid version tag"):
        update._latest_release_version()

    assert len(seen) == 1


def test_a_redirect_without_a_tag_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config.commands import update

    _fake_github(
        monkeypatch, URLError("x"), URLError("x"),
        _FakeResponse(url="https://github.com/login"),
    )

    with pytest.raises(RuntimeError, match="invalid version tag"):
        update._latest_release_version()


def test_a_server_error_is_retried_but_a_client_error_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config.commands import update

    broken = HTTPError("https://api.github.com", 502, "bad gateway", None, None)
    seen = _fake_github(monkeypatch, broken, _FakeResponse(_API_REPLY))

    assert update._latest_release_version() == "1.0.9"
    assert len(seen) == 2


def test_a_truncated_response_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config.commands import update

    seen = _fake_github(monkeypatch, IncompleteRead(b"{"), _FakeResponse(_API_REPLY))

    assert update._latest_release_version() == "1.0.9"
    assert len(seen) == 2


def test_no_pause_after_the_last_api_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config.commands import update

    _fake_github(
        monkeypatch, URLError("x"), URLError("x"), _FakeResponse(url=_PAGE_URL),
    )
    pauses: list = []
    monkeypatch.setattr(update.time, "sleep", pauses.append)

    assert update._latest_release_version() == "1.0.9"
    assert pauses == [5]


_RELEASES_REPLY = (
    b'[{"tag_name": "v1.0.9", "prerelease": false, "draft": false},'
    b' {"tag_name": "v1.0.11", "prerelease": true, "draft": false},'
    b' {"tag_name": "v1.0.12", "prerelease": true, "draft": true},'
    b' {"tag_name": "v1.0.10", "prerelease": true, "draft": false}]'
)


def test_the_stable_channel_follows_githubs_latest(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config.commands import update

    seen = _fake_github(monkeypatch, _FakeResponse(_API_REPLY))
    assert update.update_channel() == "stable"
    assert update._latest_release_version() == "1.0.9"
    assert seen[0][0].endswith("/releases/latest")


def test_the_preview_channel_takes_the_highest_published_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config.commands import update

    monkeypatch.setattr(update.sys, "platform", "linux")   # Mac 另外要求有 macOS 檔案
    update.set_update_channel("preview")
    seen = _fake_github(monkeypatch, _FakeResponse(_RELEASES_REPLY))
    # 草稿不算;版號比大小,不看 API 回傳的順序
    assert update._latest_release_version() == "1.0.11"
    assert "/releases?per_page=" in seen[0][0]


@pytest.mark.parametrize(("system", "machine", "expected"), [
    ("darwin", "arm64", "1.0.10"), ("darwin", "x86_64", "1.0.11"), ("linux", "x86_64", "1.0.12"),
])
def test_a_mac_skips_a_release_still_waiting_for_its_macos_files(
    monkeypatch: pytest.MonkeyPatch, system: str, machine: str, expected: str,
) -> None:
    from ai_config.commands import update

    def release(tag: str, *assets: str) -> dict:
        return {"tag_name": tag, "draft": False, "assets": [{"name": name} for name in assets]}

    def files(machine: str) -> list[str]:
        return [f"ai-config-macos-{machine}.tar.gz", f"ai-config-macos-{machine}.tar.gz.sha256"]

    reply = json.dumps([
        release("v1.0.12", "ai-config-linux-x86_64.tar.gz"),
        release("v1.0.11", *files("x86_64"), "ai-config-macos-arm64.tar.gz"),
        release("v1.0.10", *files("x86_64"), *files("arm64")),
    ]).encode()
    update.set_update_channel("preview")
    monkeypatch.setattr(update.sys, "platform", system)
    monkeypatch.setattr(update.platform, "machine", lambda: machine)
    _fake_github(monkeypatch, _FakeResponse(reply))
    assert update._latest_release_version() == expected


def test_a_mac_with_no_installable_preview_falls_back_to_stable(monkeypatch: pytest.MonkeyPatch) -> None:
    from ai_config.commands import update

    update.set_update_channel("preview")
    monkeypatch.setattr(update.sys, "platform", "darwin")
    monkeypatch.setattr(update.time, "sleep", lambda seconds: None)
    bare = b'[{"tag_name": "v1.0.12", "draft": false, "assets": []}]'
    _fake_github(monkeypatch, _FakeResponse(bare), _FakeResponse(bare), _FakeResponse(url=_PAGE_URL))
    assert update._latest_release_version() == "1.0.9"


def test_preview_falls_back_to_stable_when_the_list_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config.commands import update

    update.set_update_channel("preview")
    _fake_github(
        monkeypatch, URLError("timed out"), URLError("timed out"), _FakeResponse(url=_PAGE_URL),
    )
    assert update._latest_release_version() == "1.0.9"


def test_an_unknown_channel_is_refused_and_a_broken_file_means_stable(
    _channel_file: Path,
) -> None:
    from ai_config.commands import update

    with pytest.raises(ValueError, match="stable, preview"):
        update.set_update_channel("nightly")
    _channel_file.write_text("garbage\n", encoding="utf-8")
    assert update.update_channel() == "stable"


@pytest.mark.parametrize("windows", [False, True])
def test_update_without_a_version_pins_the_release_it_chose(monkeypatch, windows: bool) -> None:
    """2026-12-11: unpinned, the installer took GitHub's latest stable and a preview machine went 1.0.177 -> 1.0.174."""
    from ai_config.commands import update

    calls = {}

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["env"] = kwargs.get("env")
        return Completed()

    monkeypatch.setattr(update.subprocess, "run", fake_run)
    monkeypatch.setattr(update, "current_version", lambda: "1.0.177")
    monkeypatch.setattr(update, "_latest_release_version", lambda: "1.0.178")
    monkeypatch.setattr(update, "NATIVE_WINDOWS", windows)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    seen = {}
    monkeypatch.setattr(update, "_run_windows_update", lambda tag, script_tag: seen.update(tag=tag) or 0)

    assert update.run_update() == 0
    if windows:
        assert seen["tag"] == "v1.0.178"
    else:
        assert calls["env"]["AI_CONFIG_VERSION"] == "v1.0.178"


def test_a_refused_synced_write_leaves_the_channel_as_it_was(
    tmp_path: Path, _channel_file: Path,
) -> None:
    """Review 1.0.180: the CLI reported an error, yet the local write had already switched it."""
    import os

    from ai_config.commands import update

    if os.name == "nt":
        pytest.skip("symlink creation needs privileges on Windows")
    real = tmp_path / "elsewhere.json"
    real.write_text('{"channel": "stable"}\n', encoding="utf-8")
    link = tmp_path / "data" / "claude" / "update-channel.json"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)

    with pytest.raises(RuntimeError):
        update.set_update_channel("preview")

    assert update.update_channel() == "stable"
    assert real.read_text(encoding="utf-8") == '{"channel": "stable"}\n'
