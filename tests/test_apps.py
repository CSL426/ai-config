"""acg apps: the guide an app that cannot run acg reads through GitHub."""

import subprocess
from pathlib import Path

import pytest

from ai_config import apps, memory_paths
from ai_config.commands import apps as apps_command
from ai_config.safety import looks_like_secret


@pytest.fixture
def data_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "data"
    (repo / "memory").mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "git@github-alias:someone/notes.git"],
        check=True,
    )
    monkeypatch.setattr(memory_paths, "SCRIPT_DIR", repo)
    return repo


def test_setup_writes_the_guide_and_prints_the_line_to_paste(
    data_repo: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert apps_command.run_apps(["setup", "muse"]) == 0

    guide = (data_repo / "memory" / apps.GUIDE_NAME).read_text(encoding="utf-8")
    assert "someone/notes" in guide and "memory/MEMORY.md" in guide and "claude/skills/" in guide
    assert "memory/handoff/" in guide
    out = capsys.readouterr().out
    assert "someone/notes" in out and "memory/APPS.md" in out


def test_setup_twice_leaves_the_guide_as_it_is(data_repo: Path) -> None:
    assert apps.write_guide("someone/notes") is True
    assert apps.write_guide("someone/notes") is False


def test_the_guide_never_trips_the_credential_check() -> None:
    """It travels with every memory push; a false positive would hold the notebook back."""
    assert not looks_like_secret(apps.render_guide("someone/notes"))
    assert not looks_like_secret(apps.instructions("muse", "someone/notes"))


def test_without_a_remote_there_is_nothing_an_app_can_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "data"
    (repo / "memory").mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    monkeypatch.setattr(memory_paths, "SCRIPT_DIR", repo)

    assert apps_command.run_apps(["setup", "muse"]) == 1
    assert not (repo / "memory" / apps.GUIDE_NAME).exists()


@pytest.mark.parametrize("args", [["setup"], ["setup", "claude"], ["nope"]])
def test_unknown_forms_print_usage(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert apps_command.run_apps(args) == 1
    assert "apps" in capsys.readouterr().err
