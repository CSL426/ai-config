"""Self-update: re-run the hosted installer to fetch the latest release.

The installer already owns platform detection, asset naming, staged binary
replacement, and completion refresh — reusing it keeps a single source of
truth for install logic.
"""

import contextlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import tomllib
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .. import locking
from ..console import (
    confirm,
    log_error,
    log_header,
    log_info,
    log_success,
    log_warn,
)
from ..paths import (
    ENTRYPOINT,
    NATIVE_WINDOWS,
    scheduled_command,
    standalone_install_path,
)
from ..subproc import UTF8, background
from ..version import current_version

_DEFAULT_REPOSITORY = "CSL426/ai-config"
_DELEGATED_UPDATE = "AI_CONFIG_UPDATE_DELEGATED"
_RELEASE_VERSION = re.compile(r"^v?(\d+(?:\.\d+){1,3})$")
# (連線逾時秒數, 失敗後等多久再試);最後一次失敗就直接換轉址,不用等
_API_ATTEMPTS = ((15, 5), (30, 0))
_REDIRECT_TIMEOUT = 30
# IncompleteRead 不是 OSError:回應讀到一半斷掉時也要能重試
_CHECK_FAILURES = (OSError, ValueError, HTTPException)


def _repository() -> str:
    return os.environ.get("AI_CONFIG_TOOL_REPOSITORY", _DEFAULT_REPOSITORY)


def _installer_url(script: str, tag: str) -> str:
    """The installer as it was at the release being installed.

    It used to come from main while the binary came from the release, so an
    unreleased script change reached every install, and a downgrade ran
    today's script against an old binary.
    """
    return f"https://raw.githubusercontent.com/{_repository()}/{tag}/{script}"


def _latest_tag_from_api(timeout: int) -> object:
    request = Request(
        f"https://api.github.com/repos/{_repository()}/releases/latest",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ai-config-updater",
        },
    )
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 固定的 https 端點
        document = json.load(response)
    return document.get("tag_name") if isinstance(document, dict) else None


CHANNELS = ("stable", "preview")


def channel_path() -> Path:
    from ..autoupdate import state_dir

    return state_dir() / "update-channel"


# 跟著資料 repo 同步:每台機器各設一次,總有一台忘了而停在舊版
SYNCED_CHANNEL_FILE = Path("claude") / "update-channel.json"


def synced_channel_path() -> Path:
    from .. import paths

    return paths.SCRIPT_DIR / SYNCED_CHANNEL_FILE


def _synced_channel() -> str:
    """The channel the data repository sets; '' when it sets none or cannot be read."""
    from .. import memory_paths

    path = synced_channel_path()
    try:
        memory_paths.assert_plain_path(path, directory=False)
        if not path.is_file():
            return ""
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, RuntimeError, ValueError):
        return ""
    value = raw.get("channel") if isinstance(raw, dict) else None
    return value if value in CHANNELS else ""


def _local_channel() -> str:
    try:
        value = channel_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return value if value in CHANNELS else ""


def update_channel() -> str:
    """Which releases this machine follows: stable (GitHub's latest) or preview (any newest).

    New versions are published as prereleases and promoted to latest once
    they have held up, so installs that nobody watches stay on a tested one.
    The data repository's setting wins; this machine's own is the fallback
    when it has none. Reading either wrong only means stable, which never
    moves an install down.
    """
    return _synced_channel() or _local_channel() or "stable"


def set_update_channel(value: str) -> bool:
    """Save the channel here and, when there is a data repository, there too; True if synced."""
    from .. import memory_paths, paths

    if value not in CHANNELS:
        raise ValueError(f"channel must be one of {', '.join(CHANNELS)}")
    synced = (paths.SCRIPT_DIR / SYNCED_CHANNEL_FILE.parent).is_dir()
    if synced:
        # 先寫資料 repo:被拒時本機那份也不動,回報失敗就真的什麼都沒換
        target = synced_channel_path()
        memory_paths.assert_plain_path(target, directory=False)
        memory_paths._write_text_atomic(target, json.dumps({"channel": value}) + "\n")
    path = channel_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="utf-8")
    return synced


def _has_macos_build(release: dict) -> bool:
    """False on a Mac while a release still waits for its macOS files; they can come hours later."""
    if sys.platform != "darwin":
        return True
    machine = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
    assets = release.get("assets")
    names = {
        asset.get("name") for asset in (assets if isinstance(assets, list) else [])
        if isinstance(asset, dict)
    }
    archive = f"ai-config-macos-{machine}.tar.gz"
    return {archive, f"{archive}.sha256"} <= names


def _newest_tag_from_api(timeout: int) -> object:
    """The highest version among recent releases this machine can install, prereleases included."""
    request = Request(
        f"https://api.github.com/repos/{_repository()}/releases?per_page=30",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ai-config-updater",
        },
    )
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 固定的 https 端點
        document = json.load(response)
    tags: list[str] = [
        release["tag_name"] for release in document if isinstance(release, dict)
        and not release.get("draft") and isinstance(release.get("tag_name"), str)
        and _has_macos_build(release)
    ] if isinstance(document, list) else []
    keyed = [(key, tag) for tag in tags if (key := _version_key(tag.removeprefix("v")))]
    if not keyed:
        # 當成問不到:呼叫端會退回穩定版
        raise ValueError("no recent release has files for this machine")
    return max(keyed)[1]


def _latest_tag_from_redirect(timeout: int) -> str:
    """The release page redirects to its tag, with no API rate limit to hit."""
    request = Request(
        f"https://github.com/{_repository()}/releases/latest",
        headers={"User-Agent": "ai-config-updater"},
    )
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 固定的 https 端點
        return response.geturl().rpartition("/tag/")[2]


def _valid_release(tag: object) -> str:
    if not isinstance(tag, str) or not _RELEASE_VERSION.fullmatch(tag):
        raise RuntimeError("Latest GitHub release has an invalid version tag")
    return tag.removeprefix("v")


def _latest_release_version() -> str:
    """Ask the API, retrying once, then the release page.

    One timed-out connection used to end the check, and a machine that hit it
    every night at the scheduled hour stayed on its old version without anyone
    noticing. The time and duration in the error tell a later reader whether
    the failures cluster at that hour.
    """
    started = time.monotonic()
    failure: Exception | None = None
    # preview 問不到時退回穩定版:頂多慢一點拿到新版,不會因此降版
    lookup = _newest_tag_from_api if update_channel() == "preview" else _latest_tag_from_api
    for timeout, pause in _API_ATTEMPTS:
        try:
            return _valid_release(lookup(timeout))
        except _CHECK_FAILURES as exc:
            failure = exc
            # 4xx 是 rate limit 這類問題,馬上再問一次也一樣
            if isinstance(exc, HTTPError) and exc.code < 500:
                break
            if pause:
                time.sleep(pause)
    try:
        return _valid_release(_latest_tag_from_redirect(_REDIRECT_TIMEOUT))
    except (*_CHECK_FAILURES, RuntimeError) as exc:
        waited = int(time.monotonic() - started)
        raise RuntimeError(
            f"api.github.com: {failure}; github.com: {exc} "
            f"(gave up after {waited}s at {time.strftime('%H:%M')})"
        ) from exc


def _version_key(value: str) -> "tuple[int, ...] | None":
    match = _RELEASE_VERSION.fullmatch(value)
    if match is None:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _is_up_to_date(current: str, latest: str) -> bool:
    current_key = _version_key(current)
    latest_key = _version_key(latest)
    if current_key is None or latest_key is None:
        return current == latest
    width = max(len(current_key), len(latest_key))
    return current_key + (0,) * (width - len(current_key)) >= (
        latest_key + (0,) * (width - len(latest_key))
    )


def _standalone_candidate() -> Path:
    return standalone_install_path()


def _warn_if_updating_a_different_copy() -> None:
    """Say so when the running exe is not the one the installer manages.

    The installer and `update` both work on ~/.local/bin; a copy someone
    downloaded to the desktop is a separate file that no update will ever
    touch, and it would silently stay on its original version.
    """
    if not getattr(sys, "frozen", False):
        return
    from ..versions import is_managed

    managed = _standalone_candidate()
    try:
        running = Path(sys.executable).resolve()
        # Windows 的固定入口是啟動器,它執行的是版本目錄裡的那一份
        if running == managed.resolve() or is_managed(running):
            return
    except OSError:
        return
    log_warn(f"這個執行檔不在安裝位置:{running}")
    log_info(f"更新會套用到 {managed}(安裝腳本管理的那一份)")
    log_info("你手上這一份不會被更新,請改用安裝位置的版本,或重新下載")


def _delegate_source_update(tag: "str | None" = None) -> "int | None":
    if os.environ.get(_DELEGATED_UPDATE) == "1":
        return None
    candidate = _standalone_candidate()
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return None
    try:
        if candidate.resolve() == Path(sys.argv[0]).resolve():
            return None
        # pip/uv entry points are scripts (or zip-app launchers on Windows),
        # even when they occupy the installer's usual executable path.
        with candidate.open("rb") as stream:
            magic = stream.read(4)
        if magic not in (
            b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
            b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
        ) and not magic.startswith(b"MZ"):
            return None
        if zipfile.is_zipfile(candidate):
            return None
    except OSError:
        return None

    environment = os.environ.copy()
    environment[_DELEGATED_UPDATE] = "1"
    log_info(f"Delegating update to standalone release: {candidate}")
    completed = subprocess.run(
        [str(candidate), "update", *([tag] if tag else [])],
        env=environment,
        check=False,
    )
    return completed.returncode


def _uv_installation() -> dict | None:
    """Recognize the running uv tool, not a similarly named PATH entry."""
    prefix = Path(sys.prefix)
    if not Path(__file__).resolve().is_relative_to(prefix.resolve()):
        return None
    receipt = prefix / "uv-receipt.toml"
    if not receipt.is_file():
        return None
    with receipt.open("rb") as stream:
        tool = tomllib.load(stream)["tool"]
    requirements = tool.get("requirements", [])
    if len(requirements) != 1 or requirements[0].get("name") != "ai-config":
        raise RuntimeError("此 uv 安裝含自訂依賴，請使用 uv tool upgrade ai-config 更新")
    requirement = requirements[0]
    if "editable" in requirement or "path" in requirement:
        raise RuntimeError("此 uv 安裝來自本機原始碼，請更新原本的 checkout")
    source = requirement.get("git", "").split("?", 1)[0].removesuffix(".git")
    if source and source != f"https://github.com/{_repository()}":
        raise RuntimeError("此 uv 安裝使用不同來源，請使用 uv 更新原本的來源")
    if "url" in requirement:
        raise RuntimeError("此 uv 安裝使用自訂 URL，請使用 uv 更新原本的來源")
    bins = {
        Path(entry["install-path"]).parent
        for entry in tool.get("entrypoints", [])
        if entry.get("name") in {"acg", "ai-config"}
    }
    if len(bins) != 1:
        raise RuntimeError("無法確認 uv 的指令安裝位置")
    uv = shutil.which("uv")
    if uv is None:
        fallback = next(iter(bins)) / ("uv.exe" if NATIVE_WINDOWS else "uv")
        if fallback.is_file():
            uv = str(fallback)
    if uv is None:
        raise RuntimeError("這是 uv tool 安裝，但找不到 uv 執行檔")
    extras = requirement.get("extras", [])
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", extra) for extra in extras):
        raise RuntimeError("uv 安裝記錄含不合法的 extras")
    return {"uv": uv, "prefix": prefix, "bin": bins.pop(), "extras": extras}


def _update_uv(installation: dict, tag: str) -> int:
    """Replace a pinned release through the manager that owns the launchers."""
    extras = installation["extras"]
    package = "ai-config" + (f"[{','.join(extras)}]" if extras else "")
    requirement = f"{package} @ git+https://github.com/{_repository()}@{tag}"
    environment = {
        **os.environ,
        "UV_TOOL_DIR": str(installation["prefix"].parent),
        "UV_TOOL_BIN_DIR": str(installation["bin"]),
    }
    log_info(f"透過 uv 更新 ai-config 至 {tag}")
    try:
        result = subprocess.run(
            [installation["uv"], "tool", "install", "--reinstall",
             "--python", sys.executable, requirement],
            env=environment, check=False,
        )
    except OSError as exc:
        log_error(f"無法執行 uv 更新:{exc}")
        return 1
    if result.returncode:
        log_error("uv 更新失敗，請查看上方錯誤")
    else:
        log_success(f"ai-config 已透過 uv 更新至 {tag}")
    return result.returncode


def _powershell_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


_VERSION_PATTERN = re.compile(r"^v?\d+(\.\d+)*$")


def normalize_version(requested: str) -> "str | None":
    """Return the release tag for a requested version, or None if malformed."""
    candidate = requested.strip()
    if not _VERSION_PATTERN.match(candidate):
        return None
    return candidate if candidate.startswith("v") else f"v{candidate}"


def _windows_update_script(
    tag: "str | None" = None, interactive: bool = True, script_tag: str = "main",
) -> str:
    installer_url = _powershell_literal(_installer_url("install.ps1", script_tag))
    pin = (
        f"$env:AI_CONFIG_VERSION = {_powershell_literal(tag)}"
        if tag
        else "# no pinned version"
    )
    # 沒有主控台時進度條沒人看,Windows PowerShell 畫它還會拖慢下載好幾倍
    # 輸出被收回 Python 時,中文錯誤訊息要用 UTF-8 送,不然是 cp950 亂碼
    progress = (
        "# progress shown" if interactive else
        "$ProgressPreference = 'SilentlyContinue'; "
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8"
    )
    return "\n".join(
        (
            "$ErrorActionPreference = 'Stop'",
            progress,
            pin,
            (
                "$installer = Join-Path ([IO.Path]::GetTempPath()) "
                "('install-ai-config-' + "
                "[guid]::NewGuid().ToString('N') + '.ps1')"
            ),
            "try {",
            (
                "  Invoke-WebRequest -UseBasicParsing "
                f"-Uri {installer_url} -OutFile $installer"
            ),
            "  & $installer",
            "  exit $LASTEXITCODE",
            "}",
            "catch {",
            "  Write-Output \"x $($_.Exception.Message)\"",
            "  exit 1",
            "}",
            "finally {",
            (
                "  Remove-Item -LiteralPath $installer -Force "
                "-ErrorAction SilentlyContinue"
            ),
            "}",
        )
    )


def _run_windows_update(tag: "str | None" = None, script_tag: str = "main") -> int:
    """Install in the foreground, in this console, and wait for it.

    Windows will not overwrite a running exe, which is why this used to
    hand off to a background PowerShell and exit: the user got no
    progress, no result, and a prompt to go check the version by hand.
    Windows does allow *renaming* a running exe, so the installer moves
    this one aside and writes the new one in its place while we wait.
    """
    # The desktop app has no console: an inherited one would pop up a
    # window, and the app reads what this prints, not what PowerShell does.
    interactive = sys.stdout.isatty()
    command = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        _windows_update_script(tag, interactive, script_tag),
    ]
    # PowerShell 7 會把自己的模組路徑放進 PSModulePath;5.1 繼承後載不到
    # Get-FileHash、Expand-Archive 這些腳本模組裡的指令
    environment = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    kwargs: dict = {"env": environment}
    if not interactive:
        kwargs.update(
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, **UTF8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    try:
        completed = subprocess.run(command, check=False, **kwargs)
    except OSError as exc:
        log_error(f"無法啟動 PowerShell 安裝程式:{exc}")
        return 1
    if not interactive and completed.stdout:
        print(completed.stdout.rstrip())
    if completed.returncode != 0:
        log_error("更新失敗;目前的執行檔沒有被換掉")
    return completed.returncode


def remove_replaced_binaries() -> None:
    """Delete the exes an update moved aside; the running one refuses, which is fine."""
    if not (NATIVE_WINDOWS and getattr(sys, "frozen", False)):
        return
    # 換啟動器時舊的那支被移到 PATH 旁邊;onedir 的主程式則在版本目錄裡
    for executable in {Path(sys.executable), standalone_install_path()}:
        for leftover in executable.parent.glob(f"{executable.name}.old-*"):
            with contextlib.suppress(OSError):
                leftover.unlink()


def run_update_list() -> int:
    """Which versions are on disk and which one PATH resolves to."""
    from .. import versions

    installed = versions.installed_versions()
    if not installed:
        log_info("這台還沒有版本目錄;下次 update 會把現有的執行檔收進去")
        return 0
    active = versions.active_version()
    log_header("Installed versions")
    for name in reversed(installed):
        print(f"  {'✓' if name == active else ' '} {name}")
    log_info(f"回到上一版:{ENTRYPOINT} update <版號>")
    return 0


@contextmanager
def update_lock() -> "Iterator[bool]":
    """Hold the updater's lock, yielding whether this process got it."""
    with locking.exclusive_lock(".ai-config-update.lock") as acquired:
        yield acquired


def run_update(requested_version: "str | None" = None) -> int:
    # Two updates writing the same binary is a corrupted executable on
    # Windows, where the loser cannot even replace the file it is racing for.
    # The handoff gives no progress bar, so running it twice looks reasonable.
    # 從原始碼執行時,update 會拿著鎖轉交給 standalone 版;那個子程序拿不到鎖是因為父程序拿著
    delegated_by_holder = os.environ.get(_DELEGATED_UPDATE) == "1"
    with update_lock() as acquired:
        if not acquired and not delegated_by_holder:
            log_error("已經有一個更新正在進行")
            log_info("等它結束後再試一次;同時更新會寫壞執行檔")
            return 1
        result = _run_update(requested_version)
    # 打包版的這兩步由安裝腳本叫新版執行檔做(見 _finish_in_installed_version)
    if result == 0 and not getattr(sys, "frozen", False):
        _update_plugin()
        _refresh_after_update()
    return result


def _refresh_after_update() -> None:
    """Repair local hooks and advance an existing Remember snapshot."""
    from ..hooks import refresh_all

    refresh_all()
    _refresh_remember()


def _refresh_remember() -> None:
    from ..remember_hosts import install_codex

    try:
        lines = install_codex(installed_only=True)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        log_warn(f"{REMEMBER_REFRESH_WARNING}:{exc}")
        return
    for line in lines:
        (log_warn if "/hooks" in line else log_info)(line)


REMEMBER_REFRESH_WARNING = "Codex 的 Remember 快照沒有更新"


def _finish_in_installed_version() -> None:
    """Update /acg and repair hooks with the version now installed, not this one.

    A frozen build must not do this in its own process. On Windows the
    update used to put the new exe where the running one was, and a onefile
    build reads its own modules from that path: 1.0.93's hook repair and
    1.0.98's plugin update both died importing after the swap with "Error
    -3 while decompressing data" — the latter right after printing "Update
    complete". Where it survives, the running copy is still the old code,
    which is how 1.0.92 rewrote hooks by its own stale rules. So the
    installer asks the new executable to do it, and a switch to a version
    already on disk does the same through the stable path.
    """
    _in_installed_version("__claude-plugin", "/acg 沒有更新",
                          f"再執行一次 {ENTRYPOINT} update 會補上")
    _in_installed_version("__refresh-hooks", "hook 路徑沒有更新",
                          f"執行 {ENTRYPOINT} apply 會再修一次")


def _in_installed_version(command: str, failed: str, retry: str) -> None:
    try:
        done = subprocess.run(
            [*scheduled_command(), command],
            capture_output=True, text=True, **UTF8, timeout=300, check=False,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log_warn(f"{failed}:{exc};{retry}")
        return
    output = (done.stdout or "") + (done.stderr or "")
    if output.strip():
        print(output.rstrip())
    if done.returncode != 0:
        log_warn(f"{failed};{retry}")


def _claude_binary() -> "str | None":
    from ..claude_plugin import claude_binary

    return claude_binary()


def _reload_plugins_after_update(changed: set[str]) -> None:
    """Refresh idle herdr panes whose acg plugin just changed, when opted in."""
    from .. import agents_restart, autoupdate
    from .agents import _print_outcome

    if not changed or os.environ.get(autoupdate.SKIP_PLUGIN_RELOAD_ENV):
        return
    if not autoupdate.reload_plugins_enabled():
        return
    outcomes = agents_restart.reload_plugin_panes(kinds=changed)
    if outcomes is None:
        log_info("本機 herdr 未啟動，略過自動重新載入 plugin")
        return
    for outcome in outcomes:
        _print_outcome(outcome)


def _update_plugin() -> None:
    """Bring /acg along with the binary, installing it where it is missing.

    Three machines sat on plugin 1.0.63 while acg was at 1.0.79: nothing
    but a person remembering ever ran `claude plugin update`.
    """
    from ..claude_plugin import ensure

    changed = ensure(_repository())
    if changed:
        _reload_plugins_after_update(changed)


def _run_update(requested_version: "str | None" = None) -> int:
    tag = None
    if requested_version is not None:
        tag = normalize_version(requested_version)
        if tag is None:
            log_error(f"Not a valid version: {requested_version}")
            log_info("Expected a release version such as 1.0.13 or v1.0.13")
            return 1

    uv_installation = None
    if not getattr(sys, "frozen", False):
        try:
            uv_installation = _uv_installation()
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            log_error(f"無法更新 uv 安裝:{exc}")
            return 1
        if uv_installation is None:
            delegated = _delegate_source_update(tag)
            if delegated is not None:
                return delegated
            log_error(
                "This ai-config runs from source, not a standalone release."
            )
            log_info(
                "Update the checkout with: git pull "
                "(then `pip install -e .` if the package metadata changed)"
            )
            return 1

    _warn_if_updating_a_different_copy()

    current = current_version()
    if tag is not None:
        # A pinned version is an explicit instruction, including a downgrade, so
        # the latest-release comparison is skipped entirely.
        log_info(f"Current version: {current or 'unknown'}; installing {tag}")
    else:
        try:
            latest = _latest_release_version()
        except Exception as exc:  # noqa: BLE001 - top-level guard must not crash
            log_error(f"Could not check the latest release version: {exc}")
            return 1
        if current is None:
            log_warn("Current version is unavailable; updating once")
        else:
            log_info(f"Current version: {current}; latest release: {latest}")
            if _is_up_to_date(current, latest):
                log_success("ai-config is already up to date")
                if getattr(sys, "frozen", False):
                    _refresh_remember()
                return 0

    if tag is not None and getattr(sys, "frozen", False):
        from .. import versions

        wanted = tag.lstrip("v")
        if versions.version_binary(wanted).is_file():
            # 已經在磁碟上就只換連結:回滾不必再下載一次,也不碰網路
            try:
                switched = versions.activate(wanted)
            except versions.NeedsInstaller as exc:
                log_info(f"{exc};改為下載安裝")
            else:
                if switched:
                    log_success(f"已切換到 {wanted}")
                    _finish_in_installed_version()
                else:
                    log_info(f"已經在 {wanted}")
                    _refresh_remember()
                return 0

    # 腳本跟執行檔要出自同一個 release
    target = tag or f"v{latest.lstrip('v')}"
    if uv_installation is not None:
        return _update_uv(uv_installation, target)
    # 一定要釘住版號:沒釘時安裝腳本抓 GitHub 的 latest,也就是最新的穩定版,
    # 預覽管道會因此被降回舊版(2026-12-11,1.0.177 一跑 update 就變 1.0.174)
    if NATIVE_WINDOWS:
        return _run_windows_update(target, target)

    url = _installer_url("install.sh", target)
    log_info(f"Fetching installer from {url}")
    environment = os.environ.copy()
    environment["AI_CONFIG_VERSION"] = target
    completed = subprocess.run(
        ["bash", "-c", f'curl -fsSL "{url}" | bash'],
        check=False,
        env=environment,
    )
    if completed.returncode != 0:
        log_error("Update failed; the current binary is unchanged")
    return completed.returncode


# ─── 被動更新提示 ─────────────────────────────────────────────
# 一般指令執行時不打網路:只讀快取,過期就派一個分離的背景行程更新快取,
# 下一次指令才會看到提示。AI_CONFIG_NO_UPDATE_CHECK=1 可完全關閉。

_CHECK_INTERVAL_SECONDS = 24 * 60 * 60


def _update_check_cache_path() -> Path:
    from ..config import config_path

    return config_path().parent / "update-check.json"


def _read_update_check_cache() -> "dict | None":
    try:
        data = json.loads(
            _update_check_cache_path().read_text(encoding="utf-8")
        )
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def run_update_check_refresh() -> int:
    """背景行程進入點(隱藏命令 __update-check):抓最新版號寫入快取。"""
    import time

    try:
        latest = _latest_release_version()
    except Exception:  # noqa: BLE001 — 背景檢查失敗必須完全安靜
        return 0
    path = _update_check_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"checked_at": int(time.time()), "latest": latest}),
            encoding="utf-8",
        )
    except OSError:
        pass
    return 0


def _spawn_update_check() -> None:
    if getattr(sys, "frozen", False):
        command = [sys.executable, "__update-check"]
    else:
        command = [sys.executable, "-m", "ai_config", "__update-check"]
    kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        **background(),
    }
    with contextlib.suppress(OSError):
        subprocess.Popen(command, **kwargs)


def _offer_update(latest: str, current: str) -> None:
    """Say a release is out, and take yes for an answer right here.

    Telling someone to go and run another command is how three machines
    drift apart: each notice is seen, acknowledged, and postponed. The
    answer is one keystroke away instead. A non-interactive run never
    reaches this — the caller already checked for a terminal.
    """
    log_info(f"新版 v{latest} 可用(目前 v{current})")
    try:
        wanted = confirm("現在更新?", forceable=False)
    except (EOFError, KeyboardInterrupt):
        print()
        return
    if not wanted:
        log_info(f"稍後可執行 {ENTRYPOINT} update")
        return
    run_update(latest)


def maybe_notify_update() -> None:
    """讀快取提示新版;過期則派背景行程刷新。零網路呼叫、零阻塞。"""
    import time

    if (
        os.environ.get("AI_CONFIG_NO_UPDATE_CHECK")
        or "PYTEST_CURRENT_TEST" in os.environ
        or not sys.stdout.isatty()
    ):
        return
    cache = _read_update_check_cache()
    current = current_version()
    if (
        cache
        and current
        and isinstance(cache.get("latest"), str)
        and not _is_up_to_date(current, cache["latest"])
    ):
        _offer_update(cache["latest"], current)
    checked_at = cache.get("checked_at", 0) if cache else 0
    if time.time() - checked_at >= _CHECK_INTERVAL_SECONDS:
        _spawn_update_check()
