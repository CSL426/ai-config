"""A marked block of acg's in a shell's startup file, leaving the rest byte for byte."""

import os
import subprocess
import tempfile
from pathlib import Path

from .paths import HOME
from .subproc import NATIVE, no_window

_BOM = b"\xef\xbb\xbf"


def posix_rc() -> Path:
    """The startup file of the login shell."""
    shell = Path(os.environ.get("SHELL", "")).name
    return HOME / (".zshrc" if shell == "zsh" else ".bashrc")


def startup_files() -> list[Path]:
    """Every POSIX startup file a block may be in: the shell can change after setup."""
    return list(dict.fromkeys([posix_rc(), HOME / ".bashrc", HOME / ".zshrc"]))


def powershell_profiles() -> list[Path]:
    """Where Windows PowerShell and PowerShell 7 read functions from; none elsewhere."""
    if os.name != "nt":
        return []
    found = []
    for shell in ("powershell", "pwsh"):
        try:
            said = subprocess.run(
                [shell, "-NoProfile", "-NonInteractive", "-Command", "$PROFILE"], capture_output=True, text=True,
                **NATIVE, check=False, timeout=30, creationflags=no_window(),
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
        if said:
            found.append(Path(said))
    return found


def outside(text: str, begin: str, end: str) -> str:
    kept, inside = [], False
    for line in text.splitlines(keepends=True):
        if line.strip() == begin:
            inside = True
        elif inside and line.strip() == end:
            inside = False
        elif not inside:
            kept.append(line)
    return "".join(kept)


def closed(text: str, begin: str, end: str) -> bool:
    inside = False
    for line in text.splitlines():
        if line.strip() == begin:
            if inside:
                return False    # 前一段沒有結尾:兩段之間是使用者自己的設定
            inside = True
        elif inside and line.strip() == end:
            inside = False
    return not inside


def write(path: Path, begin: str, end: str, block: str) -> bool:
    """Write or refresh the block; whether the file changed.

    Everything outside the markers is left byte for byte, including a BOM,
    and the file keeps its permissions. A symlinked file (dotfiles) is
    written through the link. A file that is not UTF-8, or whose block has
    a begin marker without its end, raises ValueError and is not touched.
    """
    target, raw, text = _read(path, begin, end)
    bom = _BOM if raw.startswith(_BOM) else b""
    head = outside(text, begin, end).rstrip("\n")
    updated = "\n\n".join(part for part in (head, block) if part) + "\n"
    if updated == text:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = None
    if raw:
        mode = target.stat().st_mode & 0o7777
        _replace(target.with_name(target.name + ".acg-bak"), raw, mode)
    _replace(target, bom + updated.encode("utf-8"), mode)
    return True


def check(path: Path, begin: str, end: str) -> None:
    """Raise ValueError when `write` would refuse this file."""
    _read(path, begin, end)


def _read(path: Path, begin: str, end: str) -> tuple[Path, bytes, str]:
    target = path.resolve() if path.is_symlink() else path
    raw = target.read_bytes() if target.exists() else b""
    try:
        text = (raw[len(_BOM):] if raw.startswith(_BOM) else raw).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} 不是 UTF-8,沒有改它") from exc
    if not closed(text, begin, end):
        # 少了結尾標記時,開頭之後的每一行都會被當成區塊丟掉
        raise ValueError(f"{path} 的區塊少了結尾標記 {end},沒有改它")
    return target, raw, text


def _replace(target: Path, content: bytes, mode: "int | None") -> None:
    """Swap the whole file in; a new name each time, so nothing already there is written through."""
    handle, staged = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".acg-new", dir=target.parent)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(content)
        os.chmod(staged, 0o644 if mode is None else mode)
        os.replace(staged, target)
    except BaseException:
        os.unlink(staged)
        raise


def drop(path: Path, begin: str, end: str) -> bool:
    """Take the block out again; whether there was one."""
    try:
        if begin.encode("utf-8") not in path.read_bytes():
            return False
    except OSError:
        return False
    return write(path, begin, end, "")
