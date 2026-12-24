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
    for name in ("HOME", "USERPROFILE") if os.name == "nt" else ("HOME",):
        home = Path(os.environ.get(name) or ".")
        if not home.is_absolute() or not home.name.startswith(".agy-"):
            continue
        try:
            real = Path((home / AGY_ACCOUNT_MARKER).read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        if real.is_absolute() and real.is_dir() and home.parent == real:
            os.environ[name] = str(real)


_use_the_real_home()
