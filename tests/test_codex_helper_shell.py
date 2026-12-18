"""The helper-pane account wrapper, run in real shells."""

import shutil
import subprocess
import sys

import pytest

from ai_config.agent_helpers import _codex_wrapper

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells only")


def _run(tmp_path, shell, setup):
    fake = tmp_path / "codex"
    fake.write_text('#!/bin/sh\necho "home=$CODEX_HOME args=$*"\n', encoding="utf-8")
    fake.chmod(0o755)
    home = tmp_path / "chosen home"
    # 分行餵進去,alias 展開的時機才跟互動 shell 一樣
    script = "\n".join([
        *setup,
        _codex_wrapper(shell, home) + " && echo ready",
        "codex first",
        "codex set resume",
    ]) + "\n"
    done = subprocess.run(
        [shutil.which(shell), *([] if shell == "fish" else ["-s"])],
        input=script, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path), "CODEX_HOME": "/pane"},
    )
    assert done.returncode == 0, done.stderr
    ready, *lines = done.stdout.splitlines()
    assert ready == "ready"
    return lines, home


def _require(shell):
    if not shutil.which(shell):
        pytest.skip(f"{shell} is not installed")


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_user_function_survives_the_helper_launch(tmp_path, shell):
    _require(shell)
    setup = [
        'codex() { if [ "$1" = set ]; then shift; CODEX_HOME=/set command codex "$@"; '
        'else command codex "$@"; fi; }',
    ]

    lines, home = _run(tmp_path, shell, setup)

    assert lines == [f"home={home} args=first", "home=/set args=resume"]


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_user_alias_survives_the_helper_launch(tmp_path, shell):
    _require(shell)
    setup = ["shopt -s expand_aliases" if shell == "bash" else "setopt aliases"]
    setup.append("alias codex='codex --flag'")

    lines, home = _run(tmp_path, shell, setup)

    # 小弟那一次跳過 alias(它可能自己指定帳號),之後 alias 回來
    assert lines == [f"home={home} args=first", "home=/pane args=--flag set resume"]


@pytest.mark.parametrize("shell", ["bash", "dash", "ksh", "zsh"])
def test_helper_launch_without_a_user_function(tmp_path, shell):
    _require(shell)

    lines, home = _run(tmp_path, shell, [])

    # dash 與 ksh 是整個 shell 換帳號,bash 與 zsh 只換這一次
    after = home if shell in {"dash", "ksh"} else "/pane"
    assert lines == [f"home={home} args=first", f"home={after} args=set resume"]


def test_fish_user_function_survives_the_helper_launch(tmp_path):
    _require("fish")
    setup = [
        "function codex; if test \"$argv[1]\" = set; env CODEX_HOME=/set codex $argv[2..]; "
        "else; env codex $argv; end; end",
    ]

    lines, home = _run(tmp_path, "fish", setup)

    assert lines == [f"home={home} args=first", "home=/set args=resume"]
