"""Unit tests for the GUI bridge layer (ai_config/gui.py).

GuiApi wraps the CLI in-process: it whitelists commands, captures
stdout/stderr, strips ANSI, and pre-feeds stdin for push confirmations.
These tests monkeypatch ai_config.__main__.main so no repo is needed.
"""

import io
import json
import threading
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

import ai_config.__main__ as cli
from ai_config.applyplan import StalePreview
from ai_config.gui_api import GuiApi


@pytest.fixture
def api() -> GuiApi:
    return GuiApi()


def test_run_rejects_unknown_command(api: GuiApi) -> None:
    result = api.run("reset")
    assert result["code"] == 1
    assert "not allowed" in result["output"]


def test_run_rejects_unknown_tool(api: GuiApi) -> None:
    result = api.run("status", tool="vim")
    assert result["code"] == 1
    assert "Unknown tool" in result["output"]


def test_run_captures_stdout_and_strips_ansi(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_main(argv):
        print("\033[0;32m✓\033[0m done")
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    result = api.run("status", tool="claude")
    assert result["code"] == 0
    assert result["output"] == "✓ done\n"


def test_run_passes_command_and_tool(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = {}

    def fake_main(argv):
        seen["argv"] = argv
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    api.run("pull", tool="codex")
    assert seen["argv"] == ["pull", "codex"]


def test_apply_requires_preview(api: GuiApi) -> None:
    result = api.run("apply", tool="codex")
    assert result["code"] == 1
    assert "先預覽" in result["output"]


def test_push_preview_memory_scope_uses_memory_push(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []

    def fake_main(argv):
        seen.append(list(argv))
        print("review: memory notes")
        answer = input("Commit and push these changes? [y/N] ")
        print("uploaded" if answer.strip() == "y" else "cancelled")
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    monkeypatch.setattr(
        GuiApi, "_push_range", staticmethod(lambda scope: (["memory/MEMORY.md"], []))
    )
    preview = api.preview_push("memory")
    assert preview["code"] == 0 and preview["needs_confirmation"] is True
    assert preview["scope"] == "memory"
    assert preview["changed_paths"] == ["memory/MEMORY.md"]
    assert seen[-1] == ["memory", "push"]

    result = api.confirm_push("memory", preview["token"])
    assert result["code"] == 0 and "uploaded" in result["output"]
    assert seen[-1] == ["memory", "push"]


def test_push_preview_rejects_unknown_scope(api: GuiApi) -> None:
    result = api.preview_push("vim")
    assert result["code"] == 1
    assert result["error"] == "INVALID_ARGUMENT"


def test_management_api_rejects_bad_tokens_and_arguments(api: GuiApi) -> None:
    assert api.cancel_preview(123)["error"] == "INVALID_ARGUMENT"
    assert api.cancel_preview("")["code"] == 0
    assert api.confirm_apply("nope")["error"] == "STALE_PREVIEW"
    assert api.confirm_memory("nope")["error"] == "STALE_PREVIEW"
    assert api.open_memory_location("nope")["error"] == "INVALID_ARGUMENT"
    result = api.preview_apply("vim", "all")
    assert result["code"] == 1 and result["token"] == ""
    # 專案 token 的驗證不依賴資料庫是否已設定
    with pytest.raises(StalePreview):
        api._project_path("bogus")


def test_new_push_preview_discards_pending_apply_preview(api: GuiApi) -> None:
    closed = []

    class FakePlan:
        def close(self):
            closed.append(True)

    api._pending = {"kind": "apply", "token": "t", "plan": FakePlan()}
    api.preview_push("vim")  # rejected before touching git, pending untouched
    assert api._pending is not None
    api._discard_previews()
    assert api._pending is None and closed == [True]


def test_run_reports_nonzero_exit(api: GuiApi, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "main", lambda argv: 3)
    assert api.run("pull")["code"] == 3


def test_run_converts_systemexit_and_exception(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    def exits(argv):
        raise SystemExit(2)

    monkeypatch.setattr(cli, "main", exits)
    assert api.run("status")["code"] == 2

    def explodes(argv):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "main", explodes)
    result = api.run("status")
    assert result["code"] == 1
    assert "boom" in result["output"]


def test_push_requires_preview(
    api: GuiApi,
) -> None:
    result = api.run("push")
    assert result["code"] == 1
    assert "先預覽" in result["output"]


def test_push_preview_then_confirm_uses_matching_review(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_main(argv):
        print("review: one settings file")
        answer = input("Commit and push these changes? [y/N] ")
        print("uploaded" if answer.strip() == "y" else "cancelled")
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    preview = api.preview_push("codex")
    assert preview["code"] == 0
    assert preview["needs_confirmation"] is True
    assert preview["token"]
    assert "review: one settings file" in preview["output"]
    assert "cancelled" not in preview["output"]

    result = api.confirm_push("codex", preview["token"])
    assert result["code"] == 0
    assert "uploaded" in result["output"]


def test_push_confirmation_rejects_changed_review(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = ["first"]

    def fake_main(argv):
        print(f"review: {review[0]}")
        input("Commit and push these changes? [y/N] ")
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    preview = api.preview_push()
    review[0] = "changed"
    result = api.confirm_push("all", preview["token"])

    assert result["code"] == 1
    assert "已有變動" in result["output"]


def test_push_confirmation_rejects_invalid_preview(api: GuiApi) -> None:
    result = api.confirm_push("all", "missing")
    assert result["code"] == 1
    assert "重新預覽" in result["output"]


def test_run_is_serialized_by_lock(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()

    def slow_main(argv):
        entered.set()
        release.wait(timeout=5)
        return 0

    monkeypatch.setattr(cli, "main", slow_main)
    first = threading.Thread(target=api.run, args=("status",))
    first.start()
    assert entered.wait(timeout=5)
    busy = api.run("status")
    release.set()
    first.join(timeout=5)
    assert busy["code"] == 1
    assert "另一個動作" in busy["output"]


def test_package_skills_rejects_bad_input(api: GuiApi) -> None:
    assert api.package_skills("not-a-list")["code"] == 1
    result = api.package_skills([])
    assert result["code"] == 1
    assert result["zips"] == []


def test_package_skills_packages_each_and_reports(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import ai_config.gui_api as gui_mod
    import ai_config.package as package_mod

    def fake_package(name, out_dir):
        if name == "missing":
            raise package_mod.SkillNotFoundError(name)
        return out_dir / f"{name}.zip"

    monkeypatch.setattr(package_mod, "package_skill", fake_package)
    monkeypatch.setattr(gui_mod, "_package_output_dir", lambda: tmp_path)

    result = api.package_skills(["wiki888", "missing"])
    assert result["code"] == 1
    assert result["zips"] == [str(tmp_path / "wiki888.zip")]
    assert "✓ 已打包" in result["output"]
    assert "✗ 找不到技能:missing" in result["output"]

    ok = api.package_skills(["wiki888"])
    assert ok["code"] == 0
    assert ok["zips"] == [str(tmp_path / "wiki888.zip")]


def test_package_output_dir_falls_back_to_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ai_config.gui_api import _package_output_dir

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert _package_output_dir() == tmp_path
    (tmp_path / "Downloads").mkdir()
    assert _package_output_dir() == tmp_path / "Downloads"


def test_share_skills_runs_share_per_name(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def fake_main(argv):
        calls.append(argv)
        print(f"shared {argv[1]}")
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    result = api.share_skills(["alpha", "beta"])
    assert result["code"] == 0
    assert calls == [["share", "alpha"], ["share", "beta"]]
    assert "shared alpha" in result["output"]
    assert "shared beta" in result["output"]


def test_share_skills_rejects_bad_input(api: GuiApi) -> None:
    assert api.share_skills("nope")["code"] == 1
    assert api.share_skills([])["code"] == 1


def test_list_skills_reports_shared_and_shareable(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ai_config.commands.share as share_mod
    import ai_config.package as package_mod

    monkeypatch.setattr(package_mod, "available_skills", lambda: ["wiki"])
    monkeypatch.setattr(share_mod, "shareable_skill_names", lambda: ["eli5", "wiki"])
    result = api.list_skills()
    assert result["skills"] == [
        {"name": "eli5", "shared": False, "shareable": True},
        {"name": "wiki", "shared": True, "shareable": True},
    ]


def test_check_update_reports_versions(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ai_config.commands.update as update_mod
    import ai_config.version as version_mod

    monkeypatch.setattr(version_mod, "current_version", lambda: "1.0.25")
    monkeypatch.setattr(update_mod, "_latest_release_version", lambda: "1.0.26")
    result = api.check_update()
    assert result["code"] == 0
    assert result["up_to_date"] is False
    assert result["latest"] == "1.0.26"

    monkeypatch.setattr(update_mod, "_latest_release_version", lambda: "1.0.25")
    assert api.check_update()["up_to_date"] is True

    def boom():
        raise RuntimeError("offline")

    monkeypatch.setattr(update_mod, "_latest_release_version", boom)
    failed = api.check_update()
    assert failed["code"] == 1
    assert "offline" in failed["output"]


def test_run_update_invokes_update_command(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = {}

    def fake_main(argv):
        seen["argv"] = argv
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    assert api.run_update()["code"] == 0
    assert seen["argv"] == ["update"]


def test_setup_repo_builds_argv_and_validates(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = {}

    def fake_main(argv):
        seen["argv"] = argv
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    assert api.setup_repo("", "")["code"] == 1
    assert api.setup_repo(123, "")["code"] == 1

    result = api.setup_repo(" git@host:me/cfg.git ", "/tmp/dir")
    assert result["code"] == 0
    assert seen["argv"] == [
        "setup",
        "--data-dir",
        "/tmp/dir",
        "--repo-url",
        "git@host:me/cfg.git",
    ]

    api.setup_repo("git@host:me/cfg.git", "")
    # Windows 預設路徑用反斜線,不能拿字串尾巴比
    assert Path(seen["argv"][2]).parts[-2:] == (".acg", "data")


def test_get_info_reports_version_and_tools(api: GuiApi, monkeypatch) -> None:
    import ai_config.version as version_mod

    commit = "0123456789abcdef" * 2 + "01234567"
    monkeypatch.setattr(version_mod, "current_commit", lambda: commit)
    info = api.get_info()
    assert info["tools"] == ["claude", "codex", "agy"]
    assert info["version"]
    assert info["build_commit"] == commit
    assert info["repo"]
    assert info["provider"] in {"git", "gdrive"}


def test_config_info_invokes_read_only_command(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = {}

    def fake_main(argv):
        seen["argv"] = argv
        print("configuration overview")
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    result = api.config_info()

    assert result["code"] == 0
    assert result["output"] == "configuration overview\n"
    assert seen["argv"] == ["config"]


def test_setup_gdrive_builds_argv_and_validates(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = {}

    def fake_main(argv):
        seen["argv"] = argv
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    assert api.setup_gdrive(123)["code"] == 1

    result = api.setup_gdrive("/tmp/gdrive_dir")
    assert result["code"] == 0
    assert seen["argv"] == [
        "setup",
        "--provider",
        "gdrive",
        "--data-dir",
        "/tmp/gdrive_dir",
        "--gdrive-space",
        "visible",
    ]

    result = api.setup_gdrive("/tmp/gdrive_dir", " Backups/acg ")
    assert result["code"] == 0
    assert seen["argv"][-2:] == ["--gdrive-folder", "Backups/acg"]
    assert "--gdrive-space" in seen["argv"]

    # 隱藏空間沒有資料夾路徑,即使前端還留著舊值也不該送出
    result = api.setup_gdrive("/tmp/gdrive_dir", "Backups/acg", "hidden")
    assert result["code"] == 0
    assert seen["argv"][-2:] == ["--gdrive-space", "hidden"]
    assert "--gdrive-folder" not in seen["argv"]

    assert api.setup_gdrive("/tmp/gdrive_dir", "", "elsewhere")["code"] == 1


@pytest.fixture
def relogin_config(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from ai_config import config, gdrive_auth, gdrive_client, paths

    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.delenv("AI_CONFIG_PROVIDER", raising=False)
    monkeypatch.setattr(paths, "CONFIG_ERROR", None)
    repo = tmp_path / "custom-data"
    repo.mkdir()
    data_file = repo / "keep.txt"
    data_file.write_bytes(b"existing configuration\r\n")
    config.save_data_repo(
        repo,
        remote_provider="gdrive",
        gdrive_folder="Custom/Backups",
        gdrive_folder_id="existing-folder-id",
        gdrive_space="hidden",
    )
    gdrive_auth.token_file_path().write_bytes(
        b'{ "access_token": "old-token", "refresh_token": "old-refresh" }\n'
    )

    def forbidden(*args, **kwargs):
        pytest.fail("Relogin must only authorize OAuth")

    monkeypatch.setattr(cli, "main", forbidden)
    monkeypatch.setattr(gdrive_client, "GDriveClient", forbidden)
    monkeypatch.setattr(gdrive_auth, "get_valid_access_token", forbidden)
    monkeypatch.setattr(gdrive_auth, "delete_token", forbidden)
    return config.config_path(), gdrive_auth.token_file_path(), data_file


@pytest.mark.parametrize(
    ("space", "outcome"),
    [
        ("visible", "success"),
        ("hidden", "success"),
        ("hidden", "denied"),
        ("hidden", "missing_scope"),
        ("hidden", "missing_token"),
        ("hidden", "exchange_failure"),
        ("hidden", "save_failure"),
    ],
)
def test_relogin_only_replaces_token_after_successful_authorization(
    api: GuiApi,
    monkeypatch: pytest.MonkeyPatch,
    relogin_config,
    space: str,
    outcome: str,
) -> None:
    from ai_config import config, gdrive_auth

    config_file, token_file, data_file = relogin_config
    config.save_data_repo(data_file.parent, gdrive_space=space)
    before = {path: path.read_bytes() for path in relogin_config}
    before_paths = set(config_file.parent.rglob("*"))
    wanted_scope = gdrive_auth.scope_for_space(space)
    opened = []

    class FakeServer:
        server_address = ("127.0.0.1", 12345)

        def __init__(self, *args):
            pass

        def handle_request(self):
            if outcome == "denied":
                gdrive_auth._OAuthRedirectHandler.auth_error = "Authorization denied"
            else:
                gdrive_auth._OAuthRedirectHandler.auth_code = "new-auth-code"

        def server_close(self):
            pass

    def exchange(request, timeout):
        if outcome == "exchange_failure":
            raise urllib.error.URLError("offline")
        return io.BytesIO(
            json.dumps(
                {
                    "access_token": "" if outcome == "missing_token" else "new-token",
                    "refresh_token": "new-refresh",
                    "scope": "other-scope"
                    if outcome == "missing_scope"
                    else wanted_scope,
                }
            ).encode()
        )

    monkeypatch.setattr(gdrive_auth, "get_client_id", lambda environ: "test-client")
    monkeypatch.setattr(gdrive_auth, "get_client_secret", lambda environ: "")
    monkeypatch.setattr(gdrive_auth.socketserver, "TCPServer", FakeServer)
    monkeypatch.setattr(gdrive_auth.webbrowser, "open", opened.append)
    monkeypatch.setattr(gdrive_auth.urllib.request, "urlopen", exchange)
    if outcome == "save_failure":

        def fail_replace(*args):
            raise OSError("disk full")

        monkeypatch.setattr(gdrive_auth.os, "replace", fail_replace)

    result = api.relogin_gdrive()

    assert result["code"] == (0 if outcome == "success" else 1)
    assert "\x1b" not in result["output"]
    assert "new-token" not in result["output"]
    assert len(opened) == 1
    params = urllib.parse.parse_qs(urllib.parse.urlparse(opened[0]).query)
    assert params["scope"] == [wanted_scope]
    assert config_file.read_bytes() == before[config_file]
    assert data_file.read_bytes() == before[data_file]
    assert set(config_file.parent.rglob("*")) == before_paths
    if outcome == "success":
        assert gdrive_auth.load_token()["access_token"] == "new-token"
        assert "授權成功" in result["output"]
    else:
        assert token_file.read_bytes() == before[token_file]
        assert "重新登入失敗" in result["output"]
    assert api._lock.acquire(blocking=False)
    api._lock.release()


@pytest.mark.parametrize("blocked_by", ["lock", "provider", "config_error"])
def test_relogin_rejects_unavailable_actions_without_oauth(
    api: GuiApi,
    monkeypatch: pytest.MonkeyPatch,
    relogin_config,
    blocked_by: str,
) -> None:
    from ai_config import config, gdrive_auth, paths

    if blocked_by == "provider":
        config.save_data_repo(relogin_config[2].parent, remote_provider="git")
    elif blocked_by == "config_error":
        monkeypatch.setattr(paths, "CONFIG_ERROR", "invalid configuration")
    else:
        api._lock.acquire()
    before = {path: path.read_bytes() for path in relogin_config}

    def forbidden(**kwargs):
        pytest.fail("Blocked relogin must not open OAuth")

    monkeypatch.setattr(gdrive_auth, "run_oauth_flow", forbidden)
    try:
        result = api.relogin_gdrive()
        assert result["code"] == 1
        assert {path: path.read_bytes() for path in relogin_config} == before
        assert api._lock.locked() == (blocked_by == "lock")
    finally:
        if api._lock.locked():
            api._lock.release()


def test_frozen_build_without_assets_points_at_update(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ai_config import desktop as gui_module

    # 每個平台的執行檔都附前端;少了就是壞掉或太舊的那份,換新的才有用。
    # 也不能叫使用者去 build 不存在的原始碼
    monkeypatch.setattr(gui_module.sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(gui_module, "_ASSETS_DIR", tmp_path / "missing")

    assert gui_module.run_gui() == 1
    output = capsys.readouterr()
    combined = output.out + output.err
    assert "pnpm" not in combined
    assert "update" in combined


def test_source_checkout_without_assets_says_to_build(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ai_config import desktop as gui_module

    monkeypatch.delattr(gui_module.sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(gui_module, "_ASSETS_DIR", tmp_path / "missing")

    assert gui_module.run_gui() == 1
    output = capsys.readouterr()
    assert "pnpm" in output.out + output.err


def test_shortcut_on_linux_adds_a_menu_entry_and_a_desktop_icon(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux desktops find apps through .desktop files, not the binary's folder."""
    from ai_config import desktop as gui_module
    from ai_config import paths

    launcher = tmp_path / "bin" / "ai-config"
    launcher.parent.mkdir()
    launcher.write_text("binary", encoding="utf-8")
    home = tmp_path / "home"
    (home / "Desktop").mkdir(parents=True)
    monkeypatch.setattr(gui_module.sys, "platform", "linux")
    monkeypatch.setattr(paths, "standalone_install_path", lambda: launcher)
    monkeypatch.setattr(gui_module.Path, "home", lambda: home)

    assert gui_module.create_desktop_shortcut() == 0

    menu = home / ".local/share/applications/acg.desktop"
    desktop = home / "Desktop/acg.desktop"
    for entry in (menu, desktop):
        text = entry.read_text(encoding="utf-8")
        assert f"Exec={launcher} gui" in text
        assert "Type=Application" in text
    import os

    # 執行權限只在 POSIX 有意義;Windows 的 CI 也跑這個測試,那裡沒有 x 位元
    if os.name != "nt":
        assert desktop.stat().st_mode & 0o111


def test_shortcut_points_at_the_launcher_updates_keep_current(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The running exe lives in versions/<x>/; a shortcut there dies on the next update."""
    from ai_config import desktop as gui_module
    from ai_config import paths

    running = tmp_path / "versions" / "1.0.1" / "ai-config.exe"
    running.parent.mkdir(parents=True)
    running.write_text("binary", encoding="utf-8")
    launcher = tmp_path / "bin" / "ai-config.exe"
    launcher.parent.mkdir()
    launcher.write_text("binary", encoding="utf-8")
    monkeypatch.setattr(gui_module.sys, "platform", "win32")
    monkeypatch.setattr(gui_module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(gui_module.sys, "executable", str(running))
    monkeypatch.setattr(paths, "standalone_install_path", lambda: launcher)
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    captured = {}

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["script"] = cmd[-1]
        return Result()

    monkeypatch.setattr(gui_module.subprocess, "run", fake_run)

    assert gui_module.create_desktop_shortcut() == 0
    assert str(launcher) in captured["script"]
    assert "versions" not in captured["script"]
    # 桌面與開始選單各一個
    assert "GetFolderPath('Desktop')" in captured["script"]
    assert "Start Menu" in captured["script"]


def test_shortcut_builds_a_powershell_command(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_config import desktop as gui_module

    exe = tmp_path / "ai-config.exe"
    exe.write_text("binary", encoding="utf-8")
    appdata = tmp_path / "AppData"

    monkeypatch.setattr(gui_module.sys, "platform", "win32")
    monkeypatch.setattr(gui_module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(gui_module.sys, "executable", str(exe))
    monkeypatch.setenv("APPDATA", str(appdata))
    from ai_config import paths

    # 沒有固定入口時才退回執行中的 exe;這台機器自己的入口不能混進測試
    monkeypatch.setattr(paths, "standalone_install_path", lambda: tmp_path / "none")

    captured = {}

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return Result()

    monkeypatch.setattr(gui_module.subprocess, "run", fake_run)

    assert gui_module.create_desktop_shortcut() == 0
    script = captured["cmd"][-1]
    # 捷徑要帶 gui 參數,否則點下去只會跑 CLI
    assert "$s.Arguments = 'gui'" in script
    assert str(exe) in script
    assert (appdata / "Microsoft/Windows/Start Menu/Programs").is_dir()


def test_shortcut_reports_a_powershell_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_config import desktop as gui_module

    exe = tmp_path / "ai-config.exe"
    exe.write_text("binary", encoding="utf-8")

    monkeypatch.setattr(gui_module.sys, "platform", "win32")
    monkeypatch.setattr(gui_module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(gui_module.sys, "executable", str(exe))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))

    class Failure:
        returncode = 1
        stdout = ""
        stderr = "access denied"

    monkeypatch.setattr(gui_module.subprocess, "run", lambda *a, **k: Failure())

    assert gui_module.create_desktop_shortcut() == 1


def test_unshare_skills_validates_and_builds_argv(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []

    monkeypatch.setattr(cli, "main", lambda argv: seen.append(argv) or 0)

    assert api.unshare_skills("nope")["code"] == 1
    assert api.unshare_skills([])["code"] == 1

    assert api.unshare_skills(["demo"])["code"] == 0
    assert seen[-1] == ["unshare", "demo"]


def test_settings_info_reports_local_config_only(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_config import desktop as gui_module

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("settings_info must not touch the network")

    # 視窗開啟時就會呼叫,不能做 dry-run push 之類的網路往返
    monkeypatch.setattr(gui_module.subprocess, "run", fail)
    monkeypatch.setattr(GuiApi, "_redacted_remote", staticmethod(lambda: ""))

    info = api.settings_info()
    assert set(info) == {
        "provider",
        "repo",
        "remote_url",
        "gdrive_space",
        "gdrive_folder",
        "gdrive_folder_url",
        "signed_in",
        "plugin_status",
    }
    assert info["provider"] in {"git", "gdrive"}


def test_settings_info_redacts_remote_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import desktop as gui_module

    class Result:
        returncode = 0
        stdout = "https://user:secret@example.com/me/cfg.git\n"

    monkeypatch.setattr(gui_module.subprocess, "run", lambda *a, **k: Result())

    remote = GuiApi._redacted_remote()
    assert "secret" not in remote
    assert remote.endswith("example.com/me/cfg.git")


def test_browser_login_without_client_id_points_at_gh(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_config import ghauth_login

    monkeypatch.delenv("AI_CONFIG_GITHUB_CLIENT_ID", raising=False)
    monkeypatch.setattr(ghauth_login, "GITHUB_CLIENT_ID", "")
    result = api.github_start_login()
    assert result["code"] == 1
    # 講替代做法,不丟環境變數名稱
    assert "gh auth login" in result["output"]
    assert "AI_CONFIG_GITHUB_CLIENT_ID" not in result["output"]


def test_terminal_login_opens_a_terminal_running_gh(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_config import desktop as gui_module

    monkeypatch.setattr(gui_module.sys, "platform", "linux")
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    launched = {}

    def fake_popen(args, **kwargs):
        launched["args"] = args
        return object()

    monkeypatch.setattr(gui_module.subprocess, "Popen", fake_popen)
    result = api.github_terminal_login()
    assert result["code"] == 0, result
    assert "重新檢查" in result["output"]
    assert launched["args"][0] == "x-terminal-emulator"
    assert "gh auth login" in " ".join(launched["args"])


def test_terminal_login_without_gh_says_to_install_it(
    api: GuiApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    result = api.github_terminal_login()
    assert result["code"] == 1 and "cli.github.com" in result["output"]
