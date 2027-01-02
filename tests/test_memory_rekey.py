"""acg memory rekey, and status naming keys, index lines and notes to look at.

2026-12-19: the notebook held human--ai-config next to CSL-style owner keys,
because a checkout's origin was a path on another machine. Merging two keys
moves hand-written notes, so it previews first and never overwrites one.
"""

import json
import os
from pathlib import Path

import pytest

from ai_config import memory_index, memory_journal, memory_paths


@pytest.fixture
def notebook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "data" / "memory"
    (root / memory_paths.PROJECTS_NAME).mkdir(parents=True)
    monkeypatch.setattr(memory_paths, "memory_dir", lambda: root)
    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    # status 會從家目錄往下找還沒收進來的日誌:不換掉就是掃這台真的整個家目錄
    monkeypatch.setattr(memory_paths, "HOME", tmp_path / "home")
    monkeypatch.setattr(memory_paths, "CLAUDE_HOME", tmp_path / "home/.claude")
    return root


def _project(root: Path, key: str, files: dict[str, str]) -> Path:
    folder = root / memory_paths.PROJECTS_NAME / key
    for name, body in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _rekey(*args: str) -> int:
    from ai_config.commands import memory as command

    return command.run_memory(["rekey", *args])


def _dir_link(link: Path, target: Path) -> None:
    """A directory link the way each platform makes one: a Junction on Windows."""
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"cannot create a directory link here: {exc}")


def _tree(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(folder.rglob("*")) if path.is_file()
    }


def test_the_preview_moves_nothing(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _project(notebook, "human--tool", {
        "journal/today-2026-12-01.done.md": "a", "MEMORY.md": "- 舊索引\n",
    })
    new = _project(notebook, "o--tool", {"journal/today-2026-12-02.done.md": "b"})
    before = (_tree(old), _tree(new))

    assert _rekey("human--tool", "o--tool") == 0

    out = capsys.readouterr().out
    assert (_tree(old), _tree(new)) == before
    assert "日誌 1 項" in out
    assert "MEMORY.md" in out
    assert "加 --yes 才搬" in out


def test_yes_moves_journal_index_and_topics(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _project(notebook, "human--tool", {
        "journal/today-2026-12-01.done.md": "a",
        "journal/today-2026-12-03.done.md": "c",
        "journal/.gitignore": memory_journal.JOURNAL_GITIGNORE,
        "MEMORY.md": "- [部署](topics/deploy.md) — 步驟\n",
        "topics/deploy.md": "# 部署\n",
    })
    new = _project(notebook, "o--tool", {"journal/today-2026-12-02.done.md": "b"})

    assert _rekey("human--tool", "o--tool", "--yes") == 0

    assert not (notebook / memory_paths.PROJECTS_NAME / "human--tool").exists()
    assert _tree(new) == {
        "journal/.gitignore": memory_journal.JOURNAL_GITIGNORE,
        "journal/today-2026-12-01.done.md": "a",
        "journal/today-2026-12-02.done.md": "b",
        "journal/today-2026-12-03.done.md": "c",
        "MEMORY.md": "- [部署](topics/deploy.md) — 步驟\n",
        "topics/deploy.md": "# 部署\n",
    }
    out = capsys.readouterr().out
    assert "搬入 2 項日誌" in out
    assert "memory push 審過再提交" in out


def test_the_journal_count_is_the_sum_of_both(notebook: Path) -> None:
    """A journal both keys hold under one name keeps both copies."""
    _project(notebook, "human--tool", {"journal/today-2026-12-01.done.md": "old key"})
    new = _project(notebook, "o--tool", {"journal/today-2026-12-01.done.md": "new key"})

    assert _rekey("human--tool", "o--tool", "--yes") == 0

    journal = sorted(p.name for p in (new / "journal").iterdir() if p.name != ".gitignore")
    assert journal == ["today-2026-12-01.done.md", "today-2026-12-01.done.md.from-human--tool"]
    assert (new / "journal" / "today-2026-12-01.done.md").read_text(encoding="utf-8") == "new key"


def test_a_note_the_new_key_already_has_stays_for_a_person(
    notebook: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    old = _project(notebook, "human--tool", {
        "MEMORY.md": "- 舊的索引\n",
        "topics/deploy.md": "舊的部署\n",
        "topics/only-old.md": "只有舊鍵有\n",
    })
    new = _project(notebook, "o--tool", {"MEMORY.md": "- 新的索引\n", "topics/deploy.md": "新的部署\n"})

    assert _rekey("human--tool", "o--tool", "--yes") == 0

    assert (new / "MEMORY.md").read_text(encoding="utf-8") == "- 新的索引\n"
    assert (new / "topics" / "deploy.md").read_text(encoding="utf-8") == "新的部署\n"
    assert (new / "topics" / "only-old.md").read_text(encoding="utf-8") == "只有舊鍵有\n"
    assert _tree(old) == {"MEMORY.md": "- 舊的索引\n", "topics/deploy.md": "舊的部署\n"}
    out = capsys.readouterr().out
    assert "舊鍵值還留有 MEMORY.md" in out
    assert "舊鍵值還留有 topics/deploy.md" in out


def test_the_preview_names_the_clashes(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _project(notebook, "human--tool", {"MEMORY.md": "a\n"})
    _project(notebook, "o--tool", {"MEMORY.md": "b\n"})

    assert _rekey("human--tool", "o--tool") == 0

    out = capsys.readouterr().out
    assert "會留在舊鍵等人合併" in out
    assert "MEMORY.md" in out


def test_a_new_key_that_does_not_exist_is_refused_without_create(
    notebook: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    old = _project(notebook, "human--tool", {"journal/today-2026-12-01.done.md": "a"})

    assert _rekey("human--tool", "o--tool", "--yes") == 1
    assert "--create" in capsys.readouterr().err
    assert (old / "journal" / "today-2026-12-01.done.md").is_file()
    assert not (notebook / memory_paths.PROJECTS_NAME / "o--tool").exists()

    assert _rekey("human--tool", "o--tool", "--yes", "--create") == 0
    new = notebook / memory_paths.PROJECTS_NAME / "o--tool"
    assert (new / "journal" / "today-2026-12-01.done.md").read_text(encoding="utf-8") == "a"
    assert not old.exists()


def test_a_missing_old_key_is_refused(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _project(notebook, "o--tool", {})

    assert _rekey("nobody--tool", "o--tool") == 1
    assert "沒有 nobody--tool" in capsys.readouterr().err


@pytest.mark.parametrize("key", ["../outside", "a/b", ".."])
def test_a_key_that_is_not_a_folder_name_is_refused(notebook: Path, key: str) -> None:
    _project(notebook, "o--tool", {})

    assert _rekey(key, "o--tool", "--yes") == 1
    assert _rekey("o--tool", key, "--yes", "--create") == 1


def test_the_same_key_twice_is_refused(notebook: Path) -> None:
    _project(notebook, "o--tool", {"MEMORY.md": "x\n"})

    assert _rekey("o--tool", "o--tool", "--yes") == 1


@pytest.mark.parametrize("args", [[], ["only-one"], ["a", "b", "c"], ["a", "b", "--force"]])
def test_a_wrong_command_line_is_refused(notebook: Path, args: list[str]) -> None:
    assert _rekey(*args) == 1


@pytest.mark.parametrize("where", ["project", "journal", "topics"])
def test_a_link_in_either_folder_is_refused(notebook: Path, tmp_path: Path, where: str) -> None:
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "today-2026-12-01.done.md").parent.mkdir(parents=True)
    (elsewhere / "today-2026-12-01.done.md").write_text("not ours", encoding="utf-8")
    _project(notebook, "o--tool", {"MEMORY.md": "x\n"})
    projects = notebook / memory_paths.PROJECTS_NAME
    if where == "project":
        _dir_link(projects / "human--tool", elsewhere)
    else:
        old = _project(notebook, "human--tool", {"MEMORY.md": "y\n"})
        _dir_link(old / where, elsewhere)

    assert _rekey("human--tool", "o--tool", "--yes") == 1

    assert (elsewhere / "today-2026-12-01.done.md").read_text(encoding="utf-8") == "not ours"
    assert _tree(projects / "o--tool") == {"MEMORY.md": "x\n"}


def test_rekey_never_commits(notebook: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    calls: list[list[str]] = []
    real = subprocess.run

    def spy(args, *rest, **kwargs):
        calls.append(list(args))
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    _project(notebook, "human--tool", {"MEMORY.md": "a\n"})
    _project(notebook, "o--tool", {})

    assert _rekey("human--tool", "o--tool", "--yes") == 0
    assert not any("commit" in call or "push" in call for call in calls)


# ─── status:可能重複的鍵、重複索引、過大筆記 ─────────────────────────────


def test_keys_that_may_be_one_repository_are_listed(notebook: Path) -> None:
    for key in ("human--ai-config", "o--ai-config", "o--other", "loose", "work--loose", "a", "b"):
        _project(notebook, key, {})

    assert memory_index.duplicate_project_keys() == [
        ["human--ai-config", "o--ai-config"],
        ["loose", "work--loose"],
    ]


def test_large_topic_notes_are_listed_and_zero_turns_it_off(
    notebook: Path, tmp_path: Path,
) -> None:
    topics = notebook / memory_paths.TOPICS_NAME
    topics.mkdir()
    (topics / "big.md").write_bytes(b"x" * (17 * 1024))
    (topics / "small.md").write_bytes(b"x" * 1024)
    (topics / "archive").mkdir()
    (topics / "archive" / "big-details.md").write_bytes(b"x" * (40 * 1024))
    _project(notebook, "o--tool", {"topics/incident.md": "y" * (51 * 1024), "journal/x.md": "z" * 99999})

    assert [name for name, _ in memory_index.large_notes(16)] == [
        "projects/o--tool/topics/incident.md", "topics/big.md",
    ]
    assert memory_index.large_notes(0) == []

    (tmp_path / "config.json").write_text(json.dumps({"memory_note_size_warn_kb": 0}), encoding="utf-8")
    assert memory_index.note_size_warn_kb() == 0


def _status_output(capsys: pytest.CaptureFixture[str]) -> str:
    from ai_config.commands import memory_lifecycle

    memory_lifecycle._status()
    captured = capsys.readouterr()
    return captured.out + captured.err


def test_status_lists_duplicate_keys_index_lines_and_large_notes(
    notebook: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    topics = notebook / memory_paths.TOPICS_NAME
    topics.mkdir()
    (topics / "user-voice.md").write_text("# 聲音\n", encoding="utf-8")
    (topics / "big.md").write_bytes(b"x" * (20 * 1024))
    (notebook / memory_paths.INDEX_NAME).write_text(
        "# 共用記憶\n\n- [聲音](topics/user-voice.md) — 舊\n- [聲音](topics/user-voice.md) — 新\n"
        "- [大](topics/big.md) — 大\n",
        encoding="utf-8",
    )
    _project(notebook, "human--ai-config", {})
    _project(notebook, "o--ai-config", {})

    out = _status_output(capsys)

    assert "可能重複的專案鍵" in out
    assert "human--ai-config ↔ o--ai-config" in out
    assert "在索引裡不只一行" in out
    assert "topics/user-voice.md" in out
    assert "超過 16 KB" in out
    assert "topics/big.md" in out


def test_status_lists_no_large_notes_when_the_limit_is_zero(
    notebook: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    topics = notebook / memory_paths.TOPICS_NAME
    topics.mkdir()
    (topics / "big.md").write_bytes(b"x" * (20 * 1024))
    (tmp_path / "config.json").write_text(json.dumps({"memory_note_size_warn_kb": 0}), encoding="utf-8")

    out = _status_output(capsys)

    assert "topics/big.md" not in out
    assert "KB(memory_note_size_warn_kb)" not in out


def test_status_says_a_local_path_key_is_not_guaranteed(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        memory_paths, "project_key",
        lambda cwd=None: memory_paths.ProjectKey("tool", False, "local-remote"),
    )

    out = _status_output(capsys)

    assert "目前專案鍵值:tool(跨機器一致性未保證" in out
