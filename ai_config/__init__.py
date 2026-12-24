import os
from pathlib import Path

AGY_ACCOUNT_MARKER = ".acg-agy-account"


def _use_the_real_home() -> None:
    """An added Antigravity account runs in a home of links; acg must see the real one.

    A tool started by that agy inherits its HOME. Taken as is, every managed
    file would look like a link that leaves the home directory. This runs on
    import, before any module works out its paths, and the processes acg
    starts get the real home too.
    """
    home = os.environ.get("HOME", "") or (os.environ.get("USERPROFILE", "") if os.name == "nt" else "")
    if not home:
        return
    try:
        real = Path((Path(home) / AGY_ACCOUNT_MARKER).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    if real.is_absolute() and real.is_dir() and Path(home).parent == real:
        os.environ["HOME"] = str(real)
        if os.name == "nt":
            os.environ["USERPROFILE"] = str(real)


_use_the_real_home()
