"""Read process identity and liveness through each platform's native interface.

`os.kill(pid, 0)` is no liveness check on Windows: signal 0 is
CTRL_C_EVENT there, so it goes through GenerateConsoleCtrlEvent instead of
asking whether the process exists.
"""

import contextlib
import ntpath
import os
import signal
import subprocess
import sys
from pathlib import Path

from .subproc import UTF8

_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_ERROR_NO_MORE_FILES = 18
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x2


def executable_path(pid: int) -> str:
    """A native executable path for a running process without /proc."""
    if not 0 < pid <= 0xffffffff:
        return ""
    if sys.platform == "win32":
        return _windows_exe(pid)
    if sys.platform != "darwin":
        return ""
    try:
        completed = subprocess.run(
            ["/bin/ps", "-o", "comm=", "-p", str(pid)], capture_output=True,
            text=True, **UTF8, stdin=subprocess.DEVNULL, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    path = (completed.stdout or "").strip()
    return path if completed.returncode == 0 and path.startswith("/") and "\n" not in path else ""


def shell_has_no_windows_children(pid: int) -> bool:
    """Confirm the Windows pane shell exists and has no other program under it."""
    if sys.platform != "win32":
        return True
    parents = _windows_process_parents()
    if parents is None or pid not in parents:
        return False
    def children_of(parent: int) -> list[int]:
        candidates = [child for child, owner in parents.items() if owner == parent]
        if not candidates:
            return []
        # Windows 會重用 PID;只有確定子行程更早啟動才能排除它。
        born = _windows_started(parent)
        if born is None:
            return candidates
        return [child for child in candidates
                if (started := _windows_started(child)) is None or started >= born]

    children = children_of(pid)
    if not children:
        return True
    # Git for Windows 的 bin\bash.exe 只是啟動器:真正的 shell 是它底下永遠存在的
    # usr\bin\bash.exe。只認這個固定形狀,其他子行程仍代表有程式在跑
    if len(children) != 1 or children_of(children[0]):
        return False
    return _is_git_bash_shell(executable_path(pid), executable_path(children[0]))


def _is_git_bash_shell(launcher: str, child: str) -> bool:
    if not launcher or not child:
        return False
    launcher_path = Path(ntpath.normpath(launcher).replace("\\", "/"))
    if launcher_path.name.lower() != "bash.exe" or launcher_path.parent.name.lower() != "bin":
        return False
    expected = launcher_path.parent.parent / "usr" / "bin" / "bash.exe"
    return str(Path(ntpath.normpath(child).replace("\\", "/"))).lower() == str(expected).lower()


def signal_window_change(pid: int) -> None:
    """Tell a terminal program its window may have changed; ignored by whoever does not handle it."""
    if sys.platform != "win32" and pid > 0:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGWINCH)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def parent_pid(pid: int) -> "int | None":
    if os.name == "nt":
        return (_windows_process_parents() or {}).get(pid)
    try:
        # 行程名稱可能含非 UTF-8 位元組;要的欄位在名稱之後,都是 ASCII
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _kernel32():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]  # Windows-only API
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    return kernel32


def _windows_started(pid: int) -> int | None:
    import ctypes
    from ctypes import wintypes

    if not hasattr(ctypes, "WinDLL"):
        return None
    kernel = _kernel32()
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    handle = kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def _windows_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # 別的使用者或提權的行程打不開,但打不開代表它在
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED  # pyright: ignore[reportAttributeAccessIssue]  # Windows-only API
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _windows_exe(pid: int) -> str:
    import ctypes
    from ctypes import wintypes

    kernel32 = _kernel32()
    query = kernel32.QueryFullProcessImageNameW
    query.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    query.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        path = ctypes.create_unicode_buffer(32768)
        count = wintypes.DWORD(len(path))
        return path.value if query(handle, 0, path, ctypes.byref(count)) else ""
    finally:
        kernel32.CloseHandle(handle)


def _windows_process_parents() -> "dict[int, int] | None":
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = _kernel32()
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return None
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        found = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        parents: dict[int, int] = {}
        while found:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            found = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        if ctypes.get_last_error() == _ERROR_NO_MORE_FILES:  # pyright: ignore[reportAttributeAccessIssue]  # Windows-only API
            return parents
        return None
    finally:
        kernel32.CloseHandle(snapshot)
