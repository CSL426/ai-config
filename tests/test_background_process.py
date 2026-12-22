"""Background jobs, and every program they run, stay unseen on Windows."""

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ai_config import pane_driver, subproc, transcripts
from ai_config.commands import update

ROOT = Path(__file__).resolve().parent.parent
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008

_SPAWNS = {
    "pane job": lambda: pane_driver.spawn_detached(["__probe"], "w1:p1"),
    "transcript archive": lambda: transcripts.retire_later("11111111-1111-4111-8111-111111111111", ""),
    "update check": update._spawn_update_check,
}


@pytest.mark.parametrize(("platform", "expected"), [
    ("win32", {"creationflags": CREATE_NO_WINDOW}),
    ("linux", {"start_new_session": True}),
    ("darwin", {"start_new_session": True}),
])
@pytest.mark.parametrize("name", _SPAWNS)
def test_a_background_job_gets_its_own_hidden_console(
    monkeypatch: pytest.MonkeyPatch, name: str, platform: str, expected: dict,
) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(subprocess, "Popen", lambda command, **kwargs: seen.append(kwargs))
    monkeypatch.setattr(sys, "platform", platform)

    _SPAWNS[name]()

    [kwargs] = seen
    assert {k: v for k, v in kwargs.items() if k in {"creationflags", "start_new_session"}} == expected
    assert {kwargs[k] for k in ("stdin", "stdout", "stderr")} == {subprocess.DEVNULL}


@pytest.mark.parametrize(("platform", "flags"), [("win32", CREATE_NO_WINDOW), ("linux", 0)])
def test_herdr_calls_outside_a_hook_open_no_window(
    monkeypatch: pytest.MonkeyPatch, platform: str, flags: int,
) -> None:
    """The background job waits by polling herdr, so one window here is one per poll."""
    seen: list[int] = []

    def run(argv, **kwargs):
        seen.append(kwargs["creationflags"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(pane_driver.shutil, "which", lambda name: name)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "platform", platform)

    assert pane_driver.run("pane", "list") == (0, "", "")
    assert seen == [flags]


def _detached_uses(source: str) -> list[int]:
    """Lines naming DETACHED_PROCESS in code, however it was imported."""
    return [
        node.lineno for node in ast.walk(ast.parse(source))
        if (isinstance(node, ast.Attribute) and node.attr == "DETACHED_PROCESS")
        or (isinstance(node, ast.Name) and node.id == "DETACHED_PROCESS")
        or (isinstance(node, ast.Constant) and node.value == "DETACHED_PROCESS")
    ]


def test_nothing_starts_a_process_with_detached_process() -> None:
    """Windows ignores CREATE_NO_WINDOW next to DETACHED_PROCESS; use subproc.background().

    The restart job had both flags, so it had no console to hand down and
    each of its herdr calls opened a black window, several times a second.
    """
    found = [
        f"{path.relative_to(ROOT).as_posix()}:{line}"
        for path in sorted((ROOT / "ai_config").rglob("*.py"))
        for line in _detached_uses(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_the_contract_sees_every_spelling() -> None:
    assert _detached_uses("subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS")
    assert _detached_uses("from subprocess import DETACHED_PROCESS\nflags = DETACHED_PROCESS")
    assert _detached_uses("getattr(subprocess, 'DETACHED_PROCESS', 0)")
    assert not _detached_uses("subprocess.CREATE_NO_WINDOW  # not DETACHED_PROCESS")


# The job runs a console program with no flags of its own, as most of acg does.
_JOB = """
import json, os, subprocess, sys
child = subprocess.run([sys.executable, sys.argv[1]], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=30)
report = json.loads(child.stdout)
report["job"] = os.getpid()
with open(sys.argv[2] + ".tmp", "w") as out:
    json.dump(report, out)
os.replace(sys.argv[2] + ".tmp", sys.argv[2])
"""
# Windows shows a new console a moment after the program starts, so keep looking.
_CHILD = """
import ctypes, json, time
from ctypes import wintypes
kernel, user = ctypes.windll.kernel32, ctypes.windll.user32
kernel.GetConsoleWindow.restype = wintypes.HWND
user.IsWindowVisible.argtypes = [wintypes.HWND]
buffer = (wintypes.DWORD * 64)()
count = kernel.GetConsoleProcessList(buffer, 64)
visible, deadline = False, time.monotonic() + 3
while not visible and time.monotonic() < deadline:
    window = kernel.GetConsoleWindow()
    visible = bool(window and user.IsWindowVisible(window))
    time.sleep(0.05)
print(json.dumps({"console": list(buffer[:count]), "visible": visible}))
"""


@pytest.mark.skipif(sys.platform != "win32", reason="requires native consoles")
@pytest.mark.parametrize("unseen", [True, False], ids=["background", "old flags"])
def test_native_programs_run_by_a_background_job_open_no_window(tmp_path: Path, unseen: bool) -> None:
    """The old flags are the control: they show that this probe can see a window."""
    job, child, report = tmp_path / "job.py", tmp_path / "child.py", tmp_path / "report.json"
    job.write_text(_JOB, encoding="utf-8")
    child.write_text(_CHILD, encoding="utf-8")
    options = subproc.background() if unseen else {"creationflags": CREATE_NO_WINDOW | DETACHED_PROCESS}

    process = subprocess.Popen(
        [sys.executable, str(job), str(child), str(report)], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options,
    )
    assert process.wait(timeout=60) == 0
    seen = json.loads(report.read_text(encoding="utf-8"))

    assert (seen["job"] in seen["console"]) is unseen, "the child shares the job's console"
    assert seen["visible"] is not unseen
