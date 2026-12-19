"""索引是手寫的,摘要無法重建;漂移只能回報,不能自動修。"""

from pathlib import Path

from ai_config import memory_index, memory_paths


def _notebook(root: Path, index: str, notes: dict[str, str]) -> Path:
    topics = root / memory_paths.TOPICS_NAME
    topics.mkdir(parents=True)
    for name, body in notes.items():
        (topics / name).write_text(body, encoding="utf-8")
    path = root / memory_paths.INDEX_NAME
    path.write_text(index, encoding="utf-8")
    return path


def test_reports_a_note_no_index_line_points_at(tmp_path: Path) -> None:
    index = _notebook(
        tmp_path,
        "# 共用記憶\n\n- [機器](topics/machines.md) — 主機清單\n",
        {"machines.md": "# 機器\n", "gotchas.md": "# 陷阱\n"},
    )

    unlisted, dangling, _ = memory_index.index_drift(index, memory_paths.TOPICS_NAME)

    assert unlisted == ["gotchas.md"]
    assert dangling == []


def test_reports_an_index_line_pointing_at_nothing(tmp_path: Path) -> None:
    index = _notebook(
        tmp_path,
        "# 共用記憶\n\n- [已刪](topics/removed.md) — 不在了\n",
        {},
    )

    unlisted, dangling, _ = memory_index.index_drift(index, memory_paths.TOPICS_NAME)

    assert unlisted == []
    assert dangling == ["removed.md"]


def test_external_links_are_not_dangling(tmp_path: Path) -> None:
    index = _notebook(
        tmp_path,
        "# 共用記憶\n\n- [文件](https://example.com/x.md) — 外部連結\n",
        {},
    )

    assert memory_index.index_drift(index, memory_paths.TOPICS_NAME) == ([], [], [])


def test_a_tidy_notebook_reports_nothing(tmp_path: Path) -> None:
    index = _notebook(
        tmp_path,
        "# 共用記憶\n\n- [機器](topics/machines.md) — 主機清單\n",
        {"machines.md": "# 機器\n"},
    )

    assert memory_index.index_drift(index, memory_paths.TOPICS_NAME) == ([], [], [])


def test_missing_index_is_not_drift(tmp_path: Path) -> None:
    (tmp_path / memory_paths.TOPICS_NAME).mkdir()
    (tmp_path / memory_paths.TOPICS_NAME / "orphan.md").write_text("x\n")

    assert memory_index.index_drift(tmp_path / memory_paths.INDEX_NAME, memory_paths.TOPICS_NAME) == (
        [],
        [],
        [],
    )


def test_a_note_two_lines_point_at_is_duplicated(tmp_path: Path) -> None:
    """2026-12-19: the global index carried two lines each for two notes."""
    index = _notebook(
        tmp_path,
        "# 共用記憶\n\n"
        "- [聲音](topics/user-voice.md) — 舊摘要\n"
        "- [機器](topics/machines.md) — 主機清單\n"
        "- [聲音](topics/user-voice.md) — 12/17 的新摘要\n",
        {"user-voice.md": "# 聲音\n", "machines.md": "# 機器\n"},
    )

    unlisted, dangling, duplicated = memory_index.index_drift(index, memory_paths.TOPICS_NAME)

    assert duplicated == ["user-voice.md"]
    assert unlisted == []
    assert dangling == []


def test_external_links_and_conflict_copies_are_not_duplicates(tmp_path: Path) -> None:
    copy = "machines.conflict-laptop-20261201.md"
    assert memory_paths.is_conflict_copy(copy)
    index = _notebook(
        tmp_path,
        "# 共用記憶\n\n"
        "- [文件](https://example.com/machines.md) — 外部\n"
        "- [文件](https://example.com/machines.md) — 外部又一次\n"
        "- [機器](topics/machines.md) — 主機清單\n"
        f"- [副本](topics/{copy}) — 衝突副本\n"
        f"- [副本](topics/{copy}) — 衝突副本又一次\n",
        {"machines.md": "# 機器\n"},
    )

    assert memory_index.index_drift(index, memory_paths.TOPICS_NAME)[2] == []


def test_project_indexes_are_checked_too(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "memory"
    _notebook(root, "# 共用記憶\n\n- [機器](topics/machines.md) — 主機\n", {"machines.md": "x\n"})
    project = root / memory_paths.PROJECTS_NAME / "o--r"
    _notebook(
        project,
        "# 專案\n\n- [部署](topics/deploy.md) — 一\n- [部署](topics/deploy.md#步驟) — 二\n",
        {"deploy.md": "x\n"},
    )
    monkeypatch.setattr(memory_paths, "memory_dir", lambda: root)

    assert memory_index.duplicated_index_lines() == ["projects/o--r/topics/deploy.md"]
