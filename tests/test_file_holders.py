"""The Windows Restart Manager lookup, run for real on the Windows CI runners."""

import os
import sys
from pathlib import Path

import pytest

from ai_config import file_holders


def test_holders_say_nothing_where_the_platform_cannot_tell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(file_holders.sys, "platform", "linux")

    # None 是「問不出來」,不是「沒人握著」
    assert file_holders.holders(tmp_path / "x.lock") is None


@pytest.mark.skipif(sys.platform != "win32", reason="Restart Manager is Windows only")
def test_holders_names_this_process_while_it_has_the_file_open(tmp_path: Path) -> None:
    lock = tmp_path / "conv.lock"
    lock.write_text("", encoding="utf-8")

    with lock.open("rb"):
        held = file_holders.holders(lock)
    released = file_holders.holders(lock)

    assert held is not None and os.getpid() in held
    assert released == set()


@pytest.mark.skipif(sys.platform != "win32", reason="Restart Manager is Windows only")
def test_holders_of_a_file_nobody_opened_is_empty_not_unknown(tmp_path: Path) -> None:
    lock = tmp_path / "idle.lock"
    lock.write_text("", encoding="utf-8")

    assert file_holders.holders(lock) == set()
