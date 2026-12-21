"""Which processes hold a file open, where /proc cannot say.

Antigravity marks each open conversation by holding `presence/<id>.lock`. On Linux
acg reads that off /proc; native Windows has no /proc, but the Restart Manager
(the API installers use to find what blocks a file) answers the same question for
files the caller can open. macOS has neither and is not covered here.
"""

import sys
from pathlib import Path

_ERROR_MORE_DATA = 234
# 取得清單的過程中又有行程開了這個檔,清單變長,重試幾次就放棄
_ATTEMPTS = 4


def holders(path: Path) -> "set[int] | None":
    """Pids holding `path` open; None when this platform cannot tell.

    An empty set is an answer (nobody holds it). None is not: callers must not
    read it as "free".
    """
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class FileTime(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    class UniqueProcess(ctypes.Structure):
        _fields_ = [("pid", wintypes.DWORD), ("started", FileTime)]

    class ProcessInfo(ctypes.Structure):
        _fields_ = [
            ("process", UniqueProcess),
            ("app_name", ctypes.c_wchar * 256),
            ("service", ctypes.c_wchar * 64),
            ("app_type", ctypes.c_int),
            ("app_status", ctypes.c_ulong),
            ("session_id", wintypes.DWORD),
            ("restartable", wintypes.BOOL),
        ]

    rm = ctypes.WinDLL("rstrtmgr")
    rm.RmStartSession.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.LPWSTR]
    rm.RmRegisterResources.argtypes = [
        wintypes.DWORD, wintypes.UINT, ctypes.POINTER(wintypes.LPCWSTR),
        wintypes.UINT, ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p,
    ]
    rm.RmGetList.argtypes = [
        wintypes.DWORD, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT),
        ctypes.POINTER(ProcessInfo), ctypes.POINTER(wintypes.DWORD),
    ]
    rm.RmEndSession.argtypes = [wintypes.DWORD]

    session = wintypes.DWORD(0)
    # CCH_RM_SESSION_KEY 是 32 個字元,再加結尾
    key = ctypes.create_unicode_buffer(33)
    if rm.RmStartSession(ctypes.byref(session), 0, key) != 0:
        return None
    try:
        files = (wintypes.LPCWSTR * 1)(str(path))
        if rm.RmRegisterResources(session, 1, files, 0, None, 0, None) != 0:
            return None
        needed = wintypes.UINT(0)
        count = wintypes.UINT(0)
        reasons = wintypes.DWORD(0)
        code = rm.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons))
        for _ in range(_ATTEMPTS):
            if code == 0 and needed.value == 0:
                return set()
            if code not in (0, _ERROR_MORE_DATA):
                return None
            count = wintypes.UINT(needed.value)
            found = (ProcessInfo * max(needed.value, 1))()
            code = rm.RmGetList(
                session, ctypes.byref(needed), ctypes.byref(count), found, ctypes.byref(reasons),
            )
            if code == 0:
                return {found[index].process.pid for index in range(count.value)}
        return None
    finally:
        rm.RmEndSession(session)
