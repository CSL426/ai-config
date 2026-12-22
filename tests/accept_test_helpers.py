"""Agree to the list an apply shows, the way a person without a terminal does."""

import re
import subprocess
from collections.abc import Callable

_CODE = re.compile(r"--accept ([0-9a-f]{10})\b")


def shown_code(output: str) -> str:
    found = _CODE.search(output)
    assert found, output
    return found.group(1)


def run_accepting(
    run: "Callable[..., subprocess.CompletedProcess[str]]", *args: str,
) -> "subprocess.CompletedProcess[str]":
    """Run once to be shown the list, then again with the code that came with it."""
    asked = run(*args)
    assert asked.returncode == 1, asked.stdout + asked.stderr
    return run(*args, "--accept", shown_code(asked.stdout))
