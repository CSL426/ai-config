"""How to decode what a child process prints, and how to start one unseen.

`text=True` on its own decodes with the locale codepage: cp950 on the
Windows machine. A child printing UTF-8 Chinese then raised
UnicodeDecodeError inside subprocess's reader thread, where nothing
caught it. Every call names one of these instead, and replaces what it
cannot decode rather than dying on it.
"""

import locale
import sys
from typing import Any, Final, TypedDict


class Decoding(TypedDict):
    encoding: str
    errors: str


# git、gh、Node 寫的 CLI 與 Python 子程序都輸出 UTF-8,跟系統碼頁無關
UTF8: Final[Decoding] = {"encoding": "utf-8", "errors": "replace"}
# schtasks、powershell 這類 Windows 原生工具照系統碼頁輸出
NATIVE: Final[Decoding] = {
    "encoding": locale.getpreferredencoding(False),
    "errors": "replace",
}


def no_window() -> int:
    """`creationflags` for a child that must not open a console window."""
    # CREATE_NO_WINDOW 的值;subprocess 只在 Windows 上有這個常數,其他平台只收 0
    return 0x08000000 if sys.platform == "win32" else 0


def background() -> dict[str, Any]:
    """Popen options for a process that outlives this one and stays unseen.

    On Windows that is CREATE_NO_WINDOW alone: the process gets a hidden
    console of its own, and every console program it runs inherits it.
    Never add DETACHED_PROCESS. Windows then ignores CREATE_NO_WINDOW, the
    process has no console to hand down, and each child opens a window.
    """
    if sys.platform == "win32":
        return {"creationflags": no_window()}
    return {"start_new_session": True}
