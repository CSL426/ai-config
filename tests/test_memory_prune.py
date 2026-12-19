"""acg memory prune: handoff/archive/ is cleared only after a look, and never past Git."""

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ai_config import handoff, memory_paths, memory_prune

_GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=_GIT_ENV)


@pytest.fixture
def notebook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A data repository whose memory/handoff/archive/ prune works on."""
    repo = tmp_path / "data"
    root = repo / "memory"
    (root / "handoff" / "archive").mkdir(parents=True)
    _git(repo, "init", "-q")
    monkeypatch.setattr(memory_paths, "memory_dir", lambda: root)
    monkeypatch.setattr(handoff, "memory_dir", lambda: root)
    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    return root


def _stamp(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _archived(name: str, state: str, days: "float | None", body: str = "內容") -> Path:
    path = handoff.archive_dir() / name
    updated = f"updated: {_stamp(days)}\n" if days is not None else ""
    path.write_bytes(
        f"---\nthread: {name}\nproject: o--r\nstate: {state}\nauthor: a\n{updated}---\n\n{body}\n"
        .encode()
    )
    return path


def _commit(notebook: Path) -> None:
    repo = notebook.parent
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "notes")


def _prune(*flags: str) -> int:
    from ai_config.commands import memory as command

    return command.run_memory(["prune", *flags])


def test_the_preview_deletes_nothing(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    old = _archived("很舊.md", "done", 200)
    _commit(notebook)

    assert _prune() == 0

    out = capsys.readouterr().out
    assert old.is_file()
    assert "會刪 1 個" in out
    assert "很舊.md" in out
    assert "加 --yes 才刪" in out


def test_yes_deletes_only_old_finished_committed_threads(notebook: Path) -> None:
    old_done = _archived("舊的結案.md", "done", 200)
    old_claimed = _archived("舊的持有.md", "claimed", 130)
    recent = _archived("最近的.md", "done", 30)
    old_open = _archived("舊的待接.md", "open", 200)
    _commit(notebook)

    assert _prune("--yes") == 0

    assert not old_done.exists()
    assert not old_claimed.exists()
    assert recent.is_file()
    assert old_open.is_file()


def test_an_open_archived_thread_is_reported_not_deleted(
    notebook: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _archived("沒人接.md", "open", 200)
    _commit(notebook)

    assert _prune("--yes") == 0

    assert "待接手的狀態,不刪" in capsys.readouterr().out
    assert (handoff.archive_dir() / "沒人接.md").is_file()


def test_a_thread_git_does_not_have_is_kept(
    notebook: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Most of one machine's memory files were never committed; deleting those loses them for good."""
    _archived("提交過的.md", "done", 200)
    _commit(notebook)
    untracked = _archived("沒提交的.md", "done", 200)

    assert _prune("--yes") == 0

    out = capsys.readouterr().out
    assert untracked.is_file()
    assert not (handoff.archive_dir() / "提交過的.md").exists()
    assert "Git 裡沒有這一版" in out
    assert "沒提交的.md" in out


def test_a_thread_changed_since_its_commit_is_kept(notebook: Path) -> None:
    changed = _archived("改過的.md", "done", 200)
    _commit(notebook)
    changed.write_bytes(changed.read_bytes() + "\n後來補的一行\n".encode())

    plan = memory_prune.plan_archive()

    assert plan.delete == []
    assert plan.not_in_git == [changed]


def test_a_staged_but_uncommitted_change_is_kept(notebook: Path) -> None:
    changed = _archived("暫存的.md", "done", 200)
    _commit(notebook)
    changed.write_bytes(changed.read_bytes() + b"x\n")
    _git(notebook.parent, "add", "-A")

    assert memory_prune.plan_archive().not_in_git == [changed]


def test_include_untracked_deletes_what_git_lacks(notebook: Path) -> None:
    untracked = _archived("沒提交的.md", "done", 200)

    assert _prune("--yes", "--include-untracked") == 0

    assert not untracked.exists()


def test_without_git_nothing_counts_as_backed_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "plain" / "memory"
    (root / "handoff" / "archive").mkdir(parents=True)
    monkeypatch.setattr(handoff, "memory_dir", lambda: root)
    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    # 測試目錄上層若剛好是個 Git 工作區,這個檢查就測不到
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    old = _archived("很舊.md", "done", 200)

    plan = memory_prune.plan_archive()

    assert plan.delete == []
    assert plan.not_in_git == [old]
    assert plan.git_problem


def test_the_name_date_stands_in_for_a_missing_updated(notebook: Path) -> None:
    """Archiving a reused name adds the date it ended; that is enough to judge its age."""
    dated = _archived("收尾.2026-01-05.md", "done", None)
    second = _archived("收尾.2026-01-05-2.md", "done", None)
    undated = _archived("沒日期.md", "done", None)
    _commit(notebook)

    plan = memory_prune.plan_archive(now=datetime(2026, 12, 19, tzinfo=UTC))

    assert sorted(plan.delete) == sorted([dated, second])
    assert plan.undated == [undated]


def test_zero_keep_days_never_prunes(
    notebook: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"memory_handoff_archive_keep_days": 0}), encoding="utf-8",
    )
    old = _archived("很舊.md", "done", 999)
    _commit(notebook)

    assert _prune("--yes") == 0

    assert old.is_file()
    assert "不清" in capsys.readouterr().out


def test_keep_days_come_from_the_config(notebook: Path, tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"memory_handoff_archive_keep_days": 10}), encoding="utf-8",
    )
    month = _archived("一個月前.md", "done", 30)
    _commit(notebook)

    assert memory_prune.plan_archive().delete == [month]


def test_conflict_copies_and_other_files_are_left_alone(notebook: Path) -> None:
    copy = _archived("某線.conflict-host-20260101.md", "done", 300)
    other = handoff.archive_dir() / "readme.txt"
    other.write_text("x", encoding="utf-8")
    _commit(notebook)

    plan = memory_prune.plan_archive()

    assert copy not in plan.delete
    assert other not in plan.delete


def test_a_linked_note_is_refused(notebook: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.md"
    target.write_text("---\nstate: done\nupdated: 2020-01-01T00:00:00Z\n---\n", encoding="utf-8")
    link = handoff.archive_dir() / "連結.md"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this platform cannot create a symlink here")

    plan = memory_prune.plan_archive()

    assert link not in plan.delete
    assert [path for path, _ in plan.refused] == [link]
    assert target.is_file()


def test_a_linked_archive_directory_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "memory"
    (root / "handoff").mkdir(parents=True)
    real = tmp_path / "real-archive"
    real.mkdir()
    try:
        (root / "handoff" / "archive").symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this platform cannot create a symlink here")
    monkeypatch.setattr(handoff, "memory_dir", lambda: root)
    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    (real / "很舊.md").write_text("---\nstate: done\nupdated: 2020-01-01T00:00:00Z\n---\n", encoding="utf-8")

    plan = memory_prune.plan_archive()

    assert plan.delete == []
    assert plan.refused
    assert (real / "很舊.md").is_file()


def test_a_file_swapped_for_a_link_before_deleting_is_kept(notebook: Path, tmp_path: Path) -> None:
    old = _archived("很舊.md", "done", 200)
    _commit(notebook)
    plan = memory_prune.plan_archive()
    assert plan.delete == [old]

    target = tmp_path / "keep-me.md"
    target.write_text("x", encoding="utf-8")
    old.unlink()
    try:
        old.symlink_to(target)
    except OSError:
        pytest.skip("this platform cannot create a symlink here")

    result = memory_prune.apply_archive(plan)

    assert result.removed == []
    assert result.failed
    assert target.is_file()


def test_deleting_does_not_commit(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _archived("很舊.md", "done", 200)
    _commit(notebook)
    head = subprocess.run(
        ["git", "-C", str(notebook.parent), "rev-parse", "HEAD"],
        capture_output=True, check=True, env=_GIT_ENV,
    ).stdout

    assert _prune("--yes") == 0

    assert "memory push 審過再提交" in capsys.readouterr().out
    after = subprocess.run(
        ["git", "-C", str(notebook.parent), "rev-parse", "HEAD"],
        capture_output=True, check=True, env=_GIT_ENV,
    ).stdout
    assert after == head


@pytest.mark.parametrize("flags", [
    ("--bogus",), ("--project",), ("--project", "--yes"), ("--project", "a", "--all"),
    ("--project", "a", "--project", "b"),
])
def test_a_wrong_command_line_is_refused(notebook: Path, flags: "tuple[str, ...]") -> None:
    assert _prune(*flags) == 1


def test_help_prints_the_usage(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _prune("--help") == 0
    assert "memory prune [--yes]" in capsys.readouterr().out


def test_a_thread_named_with_a_date_does_not_borrow_it(notebook: Path) -> None:
    """週報.2026-01-05 is the thread's own name, not the date it was archived."""
    path = handoff.archive_dir() / "週報.2026-01-05.md"
    path.write_bytes("---\nthread: 週報.2026-01-05\nstate: done\nauthor: a\n---\n\n內容\n".encode())
    _commit(notebook)

    plan = memory_prune.plan_archive(now=datetime(2026, 12, 19, tzinfo=UTC))

    assert plan.delete == []
    assert plan.undated == [path]


def test_a_file_rewritten_after_the_preview_is_kept(notebook: Path) -> None:
    old = _archived("很舊.md", "done", 200)
    _commit(notebook)
    plan = memory_prune.plan_archive()
    assert plan.delete == [old]

    old.write_bytes(old.read_bytes() + "後來補的一行\n".encode())

    result = memory_prune.apply_archive(plan)

    assert result.removed == []
    assert [path for path, _ in result.failed] == [old]
    assert old.is_file()


def test_another_repository_named_by_the_environment_is_not_asked(
    notebook: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GIT_DIR left set by a hook would make git answer for the wrong repository."""
    note = _archived("很舊.md", "done", 200)
    _commit(notebook)
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    plan = memory_prune.plan_archive()

    assert plan.delete == [note]
    assert not plan.git_problem


def test_a_keep_limit_too_large_for_a_date_deletes_nothing(notebook: Path) -> None:
    _archived("很舊.md", "done", 2000)
    _commit(notebook)

    assert memory_prune.plan_archive(keep_days=1e300).delete == []


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_a_change_git_was_told_to_ignore_is_kept(
    notebook: Path, flag: str, capsys: pytest.CaptureFixture[str],
) -> None:
    """git diff reports such a file as unchanged even after an edit, so it proves no backup."""
    note = _archived("很舊.md", "done", 200)
    _commit(notebook)
    _git(notebook.parent, "update-index", flag, "memory/handoff/archive/很舊.md")
    note.write_bytes(note.read_bytes() + "沒提交的補充\n".encode())

    assert _prune("--yes", "--include-untracked") == 0

    out = capsys.readouterr()
    assert note.is_file()
    assert "沒提交的補充" in note.read_text(encoding="utf-8")
    assert "skip-worktree 或 assume-unchanged" in out.out + out.err
    assert memory_prune.committed_unchanged(handoff.archive_dir())[0] == set()


def test_a_bad_keep_days_stops_prune_instead_of_guessing(
    notebook: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Falling back to 120 days could delete what this machine meant to keep."""
    (tmp_path / "config.json").write_text(
        json.dumps({"memory_handoff_archive_keep_days": "365"}), encoding="utf-8",
    )
    old = _archived("很舊.md", "done", 999)
    _commit(notebook)

    assert _prune("--yes") == 1

    assert old.is_file()
    assert "memory_handoff_archive_keep_days" in capsys.readouterr().err


def test_every_run_says_how_many_days_this_machine_keeps(
    notebook: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Each machine sets its own period; one that keeps less deletes for all once it pushes."""
    (tmp_path / "config.json").write_text(
        json.dumps({"memory_handoff_archive_keep_days": 45}), encoding="utf-8",
    )

    assert _prune() == 0

    out = capsys.readouterr().out
    assert "這台機器保留 45 天" in out
    assert "memory_handoff_archive_keep_days" in out


def test_status_reports_this_machines_periods(
    notebook: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config.commands import memory_lifecycle

    (tmp_path / "config.json").write_text(
        json.dumps({"memory_handoff_archive_keep_days": 0, "memory_handoff_stale_archive_days": 7}),
        encoding="utf-8",
    )

    memory_lifecycle._report_retention()

    out = capsys.readouterr().out
    assert "結案滿 1 小時封存" in out
    assert "7 天沒動也封存" in out
    assert "封存區永不清" in out


# ─── 日誌:projects/<key>/journal/today-<日期>.done.md ───────────────────────

_TODAY = datetime(2026, 12, 19, tzinfo=UTC).date()


def _dir_link(link: Path, target: Path) -> None:
    """A directory link the way each platform makes one: a Junction on Windows."""
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("this platform cannot create a directory link here")


def _journal(notebook: Path, key: str, name: str, body: str = "日誌") -> Path:
    path = notebook / "projects" / key / "journal" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _done(notebook: Path, key: str, days_ago: int) -> Path:
    day = _TODAY - timedelta(days=days_ago)
    return _journal(notebook, key, f"today-{day.isoformat()}.done.md")


def _plan(**kwargs: object) -> memory_prune.JournalPlan:
    kwargs.setdefault("today", _TODAY)
    return memory_prune.plan_journals(**kwargs)  # type: ignore[arg-type]


def test_a_journal_preview_deletes_nothing(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    olds = [_done(notebook, "o--r", 60 + n) for n in range(12)]
    _commit(notebook)

    assert _prune() == 0

    out = capsys.readouterr().out
    assert all(path.is_file() for path in olds)
    assert "會刪 2 個日誌" in out
    assert "o--r  2 個" in out
    assert "這台機器保留 45 天(memory_journal_keep_days)" in out
    assert "加 --yes 才刪" in out


def test_yes_deletes_only_expired_finished_journals(
    notebook: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    olds = [_done(notebook, "o--r", 50 + n) for n in range(3)]
    news = [_done(notebook, "o--r", n) for n in range(10)]
    _commit(notebook)

    assert _prune("--yes") == 0

    assert not any(path.exists() for path in olds)
    assert all(path.is_file() for path in news)
    assert "已刪 3 檔" in capsys.readouterr().out


def test_age_comes_from_the_name_not_the_mtime(notebook: Path) -> None:
    """A fresh clone stamps every file with today; the name still says how old it is."""
    olds = [_done(notebook, "o--r", 100 + n) for n in range(3)]
    for n in range(10):
        _done(notebook, "o--r", n)
    for path in olds:
        os.utime(path, None)
    _commit(notebook)

    assert sorted(_plan().delete) == sorted(olds)


def test_the_cutoff_is_today_minus_the_keep_days(notebook: Path) -> None:
    for n in range(10):
        _done(notebook, "o--r", n)
    edge = _done(notebook, "o--r", 45)
    over = _done(notebook, "o--r", 46)
    _commit(notebook)

    assert _plan().delete == [over]
    assert edge.is_file()


def test_only_finished_journal_names_are_ever_touched(notebook: Path) -> None:
    for n in range(10):
        _done(notebook, "o--r", n)
    kept = [
        _journal(notebook, "o--r", "today-2020-01-01.md"),
        _journal(notebook, "o--r", "recent.md"),
        _journal(notebook, "o--r", "archive.md"),
        _journal(notebook, "o--r", ".gitignore"),
        _journal(notebook, "o--r", "today-2020-01-01.done.md.from-journal"),
        _journal(notebook, "o--r", "today-2020-01-01.done.conflict-host-20201231.md"),
        _journal(notebook, "o--r", "today-2020-02-30.done.md"),
        _journal(notebook, "o--r", "notes-2020-01-01.done.md"),
    ]
    old = _done(notebook, "o--r", 400)
    _commit(notebook)

    assert _prune("--yes") == 0

    assert not old.exists()
    assert all(path.exists() for path in kept)


def test_each_project_keeps_its_newest_few(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A project that went quiet still has its last ten days of work."""
    olds = [_done(notebook, "quiet--r", 200 + n) for n in range(3)]
    _commit(notebook)

    plan = _plan()

    assert plan.delete == []
    assert sorted(plan.projects[0].kept_for_min) == sorted(olds)
    assert _prune("--yes") == 0
    assert all(path.is_file() for path in olds)
    assert "最新的 10 個裡,留著" in capsys.readouterr().out


def test_the_minimum_counts_the_newest_by_date(notebook: Path) -> None:
    dates = [60, 61, 62, 63, 64]
    paths = {n: _done(notebook, "o--r", n) for n in dates}
    _commit(notebook)

    plan = _plan(keep_min=2)

    assert sorted(plan.delete) == sorted(paths[n] for n in (62, 63, 64))


def test_zero_keep_days_never_prunes_journals(
    notebook: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "config.json").write_text(json.dumps({"memory_journal_keep_days": 0}), encoding="utf-8")
    olds = [_done(notebook, "o--r", 300 + n) for n in range(15)]
    _commit(notebook)

    assert _prune("--yes") == 0

    assert all(path.is_file() for path in olds)
    assert "memory_journal_keep_days 是 0,日誌不清" in capsys.readouterr().out


def test_journal_settings_come_from_the_config(notebook: Path, tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"memory_journal_keep_days": 5, "memory_journal_keep_min": 1}), encoding="utf-8",
    )
    newest = _done(notebook, "o--r", 1)
    week = _done(notebook, "o--r", 7)
    _commit(notebook)

    plan = _plan()

    assert plan.delete == [week]
    assert newest.is_file()


def test_a_linked_journal_directory_is_skipped_and_reported(
    notebook: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for n in range(15):
        day = (_TODAY - timedelta(days=100 + n)).isoformat()
        (elsewhere / f"today-{day}.done.md").write_text("x", encoding="utf-8")
    (notebook / "projects" / "linked--r").mkdir(parents=True)
    _dir_link(notebook / "projects" / "linked--r" / "journal", elsewhere)

    plan = _plan()

    assert plan.delete == []
    assert [path.name for path, _ in plan.refused] == ["journal"]
    assert _prune("--yes", "--include-untracked") == 0
    assert len(list(elsewhere.iterdir())) == 15
    assert "跳過" in capsys.readouterr().out


def test_a_linked_project_directory_is_skipped(notebook: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere-project"
    (elsewhere / "journal").mkdir(parents=True)
    for n in range(15):
        (elsewhere / "journal" / f"today-{(_TODAY - timedelta(days=100 + n)).isoformat()}.done.md").write_text(
            "x", encoding="utf-8",
        )
    (notebook / "projects").mkdir(parents=True, exist_ok=True)
    _dir_link(notebook / "projects" / "linked--r", elsewhere)

    plan = _plan(include_untracked=True)

    assert plan.delete == []
    assert [path.name for path, _ in plan.refused] == ["linked--r"]


def test_a_linked_journal_file_is_skipped(notebook: Path, tmp_path: Path) -> None:
    for n in range(10):
        _done(notebook, "o--r", n)
    target = tmp_path / "outside.md"
    target.write_text("x", encoding="utf-8")
    link = notebook / "projects" / "o--r" / "journal" / f"today-{(_TODAY - timedelta(days=90)).isoformat()}.done.md"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this platform cannot create a symlink here")

    plan = _plan(include_untracked=True)

    assert link not in plan.delete
    assert plan.projects[0].refused[0][0] == link
    assert target.is_file()


def test_the_machines_own_journal_links_are_never_reached(notebook: Path) -> None:
    """memory/journal/ holds this machine's unadopted journals; prune only reads projects/."""
    local = notebook / "journal" / "some-project"
    local.mkdir(parents=True)
    old = local / "today-2020-01-01.done.md"
    old.write_text("x", encoding="utf-8")
    for n in range(12):
        (local / f"today-2020-02-{n + 1:02d}.done.md").write_text("x", encoding="utf-8")
    _commit(notebook)

    assert _prune("--yes", "--include-untracked") == 0

    assert old.is_file()


def test_journals_git_lacks_are_kept_unless_asked(
    notebook: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    for n in range(10):
        _done(notebook, "o--r", n)
    _commit(notebook)
    untracked = _done(notebook, "o--r", 80)

    assert _prune("--yes") == 0

    assert untracked.is_file()
    assert "Git 裡沒有這一版" in capsys.readouterr().out
    assert _prune("--yes", "--include-untracked") == 0
    assert not untracked.exists()


def test_project_narrows_the_run_to_one_key(
    notebook: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    mine = [_done(notebook, "a--r", 60 + n) for n in range(12)]
    theirs = [_done(notebook, "b--r", 60 + n) for n in range(12)]
    archived = _archived("很舊.md", "done", 999)
    _commit(notebook)

    assert _prune("--yes", "--project", "a--r") == 0

    assert sum(path.exists() for path in mine) == 10
    assert all(path.is_file() for path in theirs)
    assert archived.is_file()
    assert "handoff/archive/ 不在這次範圍" in capsys.readouterr().out


def test_an_unknown_project_is_refused(notebook: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _done(notebook, "a--r", 60)

    assert _prune("--project", "nope--r") == 1
    assert "nope--r" in capsys.readouterr().err


def test_all_is_the_default(notebook: Path) -> None:
    olds = [_done(notebook, key, 60 + n) for key in ("a--r", "b--r") for n in range(11)]
    _commit(notebook)

    assert _prune("--all", "--yes") == 0

    assert sum(not path.exists() for path in olds) == 2


def test_a_journal_rewritten_after_the_preview_is_kept(notebook: Path) -> None:
    for n in range(10):
        _done(notebook, "o--r", n)
    old = _done(notebook, "o--r", 90)
    _commit(notebook)
    plan = _plan()
    old.write_text("改過了", encoding="utf-8")

    result = memory_prune.apply_journals(plan)

    assert old.is_file()
    assert result.failed and result.failed[0][0] == old


def test_prune_never_commits_journal_deletions(notebook: Path) -> None:
    olds = [_done(notebook, "o--r", 60 + n) for n in range(12)]
    _commit(notebook)
    head = subprocess.run(
        ["git", "-C", str(notebook.parent), "rev-parse", "HEAD"],
        capture_output=True, check=True, env=_GIT_ENV,
    ).stdout

    assert _prune("--yes") == 0

    assert sum(not path.exists() for path in olds) == 2
    after = subprocess.run(
        ["git", "-C", str(notebook.parent), "rev-parse", "HEAD"],
        capture_output=True, check=True, env=_GIT_ENV,
    ).stdout
    assert after == head


def test_status_counts_expired_journals_and_hints_past_the_threshold(
    notebook: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config.commands import memory_lifecycle

    (tmp_path / "config.json").write_text(json.dumps({"memory_journal_prune_hint": 2}), encoding="utf-8")
    old = datetime.now(UTC).date()
    for n in range(13):
        _journal(notebook, "o--r", f"today-{(old - timedelta(days=60 + n)).isoformat()}.done.md")

    memory_lifecycle._report_retention()

    out = capsys.readouterr().out
    assert ".done.md 保留 45 天,每個專案至少留 10 個;目前過期 3 個" in out
    assert "memory prune" in out


def test_status_says_zero_when_nothing_is_expired(
    notebook: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config.commands import memory_lifecycle

    _journal(notebook, "o--r", "today-2026-01-01.md")

    memory_lifecycle._report_retention()

    out = capsys.readouterr().out
    assert "目前過期 0 個" in out
    assert "memory prune 看要刪哪些" not in out
