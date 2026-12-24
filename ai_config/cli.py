import os
import sys

_ENTRYPOINT_NAMES = {"ai-config", "acg"}


def _claim_entrypoint_name() -> None:
    # paths.ENTRYPOINT is read once at import, so this must run before
    # anything imports paths — otherwise usage says "./ai-config.sh".
    # argv[0] is only trustworthy when launched via an installed script;
    # pytest and `python -m ai_config` would otherwise leak "__main__.py".
    name = os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    name = name.removesuffix(".exe")
    if name not in _ENTRYPOINT_NAMES:
        name = "ai-config"
    os.environ.setdefault("AI_CONFIG_ENTRYPOINT", name)


def console_main() -> int:
    _claim_entrypoint_name()
    from ai_config import __main__ as command
    from ai_config import cli_dispatch

    # 兩邊都在 import 時從 paths 取得名稱;paths 若比這裡早載入就會是預設值
    command.ENTRYPOINT = os.environ["AI_CONFIG_ENTRYPOINT"]
    cli_dispatch.ENTRYPOINT = command.ENTRYPOINT
    try:
        return command.main()
    except KeyboardInterrupt:
        # PyInstaller 對未攔截例外會跳錯誤視窗;Ctrl+C 應該安靜退出。
        print()
        print("Cancelled.", file=sys.stderr)
        return 130


def launched_by_double_click() -> bool:
    """Detect a private console, including a frozen onefile bootloader."""
    if sys.platform != "win32":
        return False
    if os.environ.get("AI_CONFIG_FORCE_DOUBLE_CLICK") == "1":
        return True
    # WSL 給 Windows 程式一個只有它自己的主控台,看起來跟雙擊一樣;
    # 啟動腳本透過 WSLENV 說明來處(見 install.ps1 的 Git Bash 啟動器)
    if os.environ.get("AI_CONFIG_WSL") == "1":
        return False
    return owns_console()


def owns_console() -> bool:
    """Only claim consoles attached to us and our own onefile bootloader."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        get_processes = ctypes.windll.kernel32.GetConsoleProcessList
        get_processes.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
        get_processes.restype = wintypes.DWORD
        buffer = (wintypes.DWORD * 64)()
        count = get_processes(buffer, len(buffer))
        # Zero is failure; a count above capacity means no PIDs were returned.
        if not 0 < count <= len(buffer):
            return False
        attached = set(buffer[:count])
        if attached == {os.getpid()}:
            return True
        # A shell also gives two processes. Verify both the parent PID and
        # executable before treating it as ours: PyInstaller's onefile
        # bootloader, or the Windows launcher on PATH.
        return (
            bool(getattr(sys, "frozen", False))
            and attached == {os.getpid(), os.getppid()}
            and _parent_is_ours()
        )
    except (AttributeError, OSError, ValueError):
        return False


def _parent_is_ours() -> bool:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.windll.kernel32  # pyright: ignore[reportAttributeAccessIssue]  # Windows-only API
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    process = kernel.OpenProcess(0x1000, False, os.getppid())
    if not process:
        return False
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if not kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
            return False
        ours = [sys.executable]
        launcher = os.environ.get("AI_CONFIG_LAUNCHER")
        if launcher:
            ours.append(launcher)
        return any(_same_file(path.value, candidate) for candidate in ours)
    finally:
        kernel.CloseHandle(process)


def _same_file(first: str, second: str) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def gui_assets_bundled() -> bool:
    """True when this build ships the GUI frontend (Windows release only)."""
    from ai_config.desktop import gui_index_path

    return gui_index_path().is_file()


def standalone_main() -> int:
    """Entry point for the PyInstaller build.

    Running with no arguments means no command was given, which is exactly
    what a double-click produces. When this build carries the desktop app,
    that opens it — deliberately NOT gated on detecting the double-click,
    because that detection is a single Win32 call that can be wrong, and
    being wrong there means the window vanishes with nothing to read.
    Typing `acg` bare in a shell opens the app too, which is a reasonable
    reading of the bare command.

    Everything else behaves as the CLI always has; the window is only held
    open when this process owns the console, since that console dies with
    the process and would take the output with it.
    """
    _claim_entrypoint_name()
    if sys.argv[1:2] in (
        ["__git-credential"], ["__memory-project-entry"],
        ["__handoff-statusline"], ["__handoff-reminder"], ["__channel"],
        ["__refresh-hooks"], ["__claude-plugin"], ["__agy-hook"],
        ["__retire-transcript"], ["__handoff-restart"], ["__session-rename"], ["__agy-prepare"],
    ):
        # git 把我們當 credential helper 呼叫:stdout 是憑證協定的通道,
        # 不能印任何提示;從沒有主控台的 Desktop 叫起來時 Windows 會配一個新
        # 主控台,看起來像雙擊,若照一般流程就會往 stdout 印「按 Enter 關閉」
        return console_main()
    from .commands.update import remove_replaced_binaries

    remove_replaced_binaries()
    no_arguments = len(sys.argv) <= 1
    if no_arguments and gui_assets_bundled():
        # 從 cmd 打 acg 時 acg.cmd 會等 exe 結束,不放背景 cmd 就卡到視窗關閉。
        # 雙擊則留在前景:開不起來時還能停住主控台讓人讀錯誤
        if not launched_by_double_click():
            from ai_config.desktop import detach_and_run_gui

            if detach_and_run_gui():
                return 0
        code = _run_gui_guarded()
        if code == 0:
            return code
        # 開不起來時不能直接結束:雙擊的 console 會隨行程消失,
        # 使用者只會看到視窗閃一下,拿不到任何線索
        _pause_before_closing()
        return code

    keep_window = launched_by_double_click()
    if keep_window and no_arguments:
        print("acg 是命令列工具,請在 PowerShell 或 cmd 視窗裡執行,例如:")
        print("    acg status")
        print()
    code = console_main()
    # 剛跑完 update 時,執行中的仍是舊版;再問一次「要不要更新」是自相矛盾
    if code == 0 and sys.argv[1:2] != ["update"]:
        # 指令做完才提示:中途插話會打斷正在讀輸出的人
        from .commands.update import maybe_notify_update

        maybe_notify_update()
    gui_launch = sys.argv[1:] in (
        ["gui"],
        ["desktop"],
        ["gui", "--wait"],
        ["desktop", "--wait"],
    )
    if keep_window and (not gui_launch or code != 0):
        _pause_before_closing()
    return code


def _run_gui_guarded() -> int:
    """Start the desktop app, turning any failure into a readable message."""
    from ai_config.desktop import run_gui

    try:
        return run_gui()
    except Exception as exc:  # noqa: BLE001 - 最後一道防線,不能讓視窗直接消失
        print(f"桌面版啟動失敗:{type(exc).__name__}: {exc}", file=sys.stderr)
        print(
            "在 PowerShell 執行 acg gui --wait 可以看到完整錯誤訊息。",
            file=sys.stderr,
        )
        return 1


def _pause_before_closing() -> None:
    # 沒有可讀的 stdin 就沒有人能按 Enter。工作排程器直接啟動 exe 時給的
    # 標準控制代碼是無效的,input() 既讀不到東西也不會拋 EOFError,行程
    # 會一直停在這裡;Windows 上實測卡了 12 分鐘只燒 0.3 秒 CPU
    if not _stdin_can_answer():
        return
    # 提示走 stderr:stdout 可能是別的程式在讀的管線
    print(file=sys.stderr)
    try:
        sys.stderr.write("按 Enter 關閉視窗…")
        sys.stderr.flush()
        input()
    except (EOFError, KeyboardInterrupt, OSError):
        pass


def _stdin_can_answer() -> bool:
    """Whether a person could actually type into this process."""
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return False
    try:
        if not stream.isatty():
            return False
        return sys.platform != "win32" or _windows_console(stream)
    except (AttributeError, OSError, ValueError):
        return False


def _windows_console(stream) -> bool:
    """Windows 的 NUL 也是字元裝置,isatty() 會說是:排程以 DEVNULL 當 stdin
    起的子行程因此印出「按 Enter」。只有真的主控台 GetConsoleMode 才會成功。
    """
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.windll.kernel32  # pyright: ignore[reportAttributeAccessIssue]  # Windows-only API
    kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetConsoleMode.restype = wintypes.BOOL
    mode = wintypes.DWORD()
    return bool(kernel.GetConsoleMode(msvcrt.get_osfhandle(stream.fileno()), ctypes.byref(mode)))  # pyright: ignore[reportAttributeAccessIssue]  # Windows-only API
