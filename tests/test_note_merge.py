"""Notes both machines edited never stop a sync, and neither side's lines are lost.

Reported three times on 2026-12-10/11: two machines each inserted a row at
the top of the same table in a topic note (or appended to one journal), one
of them had not saved yet, and from then on `acg pull` refused and the
nightly push recorded "落後遠端且無法自動接上" every night.
"""

import subprocess
from pathlib import Path

import pytest
from push_helpers import patch_push

from ai_config import autopush, note_merge
from ai_config.commands import push, sync

TOPIC = "memory/topics/source-evaluation.md"
TABLE = "| 工具 | 評等 |\n|---|---|\n| old | ★3 |\n"
MINE_ROW = "| mine-tool | ★4 |\n"
OTHER_ROW = "| other-tool | ★2 |\n"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=True, text=True,
        encoding="utf-8",
    ).stdout.strip()


def _clone(remote: Path, path: Path, name: str) -> Path:
    subprocess.run(["git", "clone", "-q", str(remote), str(path)], check=True)
    git(path, "config", "user.name", name)
    git(path, "config", "user.email", f"{name}@example.com")
    return path


@pytest.fixture
def machines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> "tuple[Path, Path]":
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(remote)], check=True)
    seed = _clone(remote, tmp_path / "seed", "seed")
    git(seed, "checkout", "-q", "-b", "main")
    (seed / "claude").mkdir()
    (seed / "claude/settings.json").write_text("{}\n", encoding="utf-8")
    (seed / TOPIC).parent.mkdir(parents=True)
    (seed / TOPIC).write_text(TABLE, encoding="utf-8")
    (seed / "memory/MEMORY.md").write_text("# Notes\n", encoding="utf-8")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "init")
    git(seed, "push", "-q", "origin", "main")
    mine = _clone(remote, tmp_path / "mine", "mine")
    other = _clone(remote, tmp_path / "other", "other")
    monkeypatch.setattr(sync, "SCRIPT_DIR", mine)
    monkeypatch.setattr(autopush, "SCRIPT_DIR", mine)
    patch_push(monkeypatch, "SCRIPT_DIR", mine)
    patch_push(monkeypatch, "configured_remote_provider", lambda: "git")
    patch_push(monkeypatch, "_remote_is_read_only", lambda: False)
    monkeypatch.setattr(note_merge, "host_name", lambda: "this-host")
    return mine, other


def _insert_row(text: str, row: str) -> str:
    head, _, rest = text.partition("|---|---|\n")
    return f"{head}|---|---|\n{row}{rest}"


def _other_commits(other: Path, path: str, text: "str | None") -> None:
    target = other / path
    if text is None:
        git(other, "rm", "-q", path)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        git(other, "add", path)
    git(other, "commit", "-qm", "other machine")
    git(other, "push", "-q", "origin", "main")


def _both_insert_a_row(mine: Path, other: Path) -> None:
    _other_commits(other, TOPIC, _insert_row(TABLE, OTHER_ROW))
    (mine / TOPIC).write_text(_insert_row(TABLE, MINE_ROW), encoding="utf-8")
    git(mine, "fetch", "-q")


def _behind(repo: Path) -> int:
    return int(git(repo, "rev-list", "--count", "HEAD..@{upstream}"))


def _lines(path: Path) -> list[str]:
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n").splitlines()


def _assert_both_rows(note: Path) -> None:
    lines = _lines(note)
    for row in (MINE_ROW, OTHER_ROW, "| old | ★3 |\n", "| 工具 | 評等 |\n"):
        assert lines.count(row.rstrip("\n")) == 1, (row, lines)


# ─── acg pull ────────────────────────────────────────────────


def test_pull_merges_rows_both_machines_added_to_one_table(machines) -> None:
    mine, other = machines
    _both_insert_a_row(mine, other)

    assert sync.fast_forward_to_upstream(_behind(mine)) is True

    assert _behind(mine) == 0
    _assert_both_rows(mine / TOPIC)
    # 合併結果仍是尚未保存的改動,由下一次 memory push 照常審查、推送
    assert git(mine, "status", "--porcelain", "--", TOPIC) == f"M {TOPIC}"
    assert not note_merge.journal_dir(mine).exists()


def test_a_windows_checkout_merges_without_doubling_the_note(machines) -> None:
    """autocrlf: the file is CRLF, the blobs are LF; compared raw every line differs."""
    mine, other = machines
    git(mine, "config", "core.autocrlf", "true")
    (mine / TOPIC).unlink()
    git(mine, "checkout", "--", TOPIC)
    assert b"\r\n" in (mine / TOPIC).read_bytes()
    _other_commits(other, TOPIC, _insert_row(TABLE, OTHER_ROW))
    local = _insert_row(TABLE, MINE_ROW).replace("\n", "\r\n")
    (mine / TOPIC).write_bytes(local.encode("utf-8"))
    git(mine, "fetch", "-q")

    assert sync.fast_forward_to_upstream(_behind(mine)) is True

    _assert_both_rows(mine / TOPIC)
    assert b"\n" not in (mine / TOPIC).read_bytes().replace(b"\r\n", b""), "換行照本機的 CRLF"


def test_a_new_local_note_the_remote_also_added_is_merged(machines) -> None:
    mine, other = machines
    path = "memory/topics/fresh.md"
    _other_commits(other, path, "# Fresh\nfrom other\n")
    (mine / path).write_text("# Fresh\nfrom mine\n", encoding="utf-8")
    git(mine, "fetch", "-q")

    assert sync.fast_forward_to_upstream(_behind(mine)) is True

    lines = _lines(mine / path)
    assert "from other" in lines and "from mine" in lines


def test_a_note_the_remote_removed_survives_as_a_conflict_copy(machines) -> None:
    """Another machine archived (moved) a handoff this machine was still editing."""
    mine, other = machines
    handoff = "memory/handoff/line.md"
    _other_commits(other, handoff, "## Goal\nship\n")
    git(mine, "pull", "-q")
    (other / "memory/handoff/archive").mkdir()
    git(other, "mv", handoff, "memory/handoff/archive/line.md")
    git(other, "commit", "-qm", "archive")
    git(other, "push", "-q", "origin", "main")
    (mine / handoff).write_text("## Goal\nship\n## Next\nlocal step\n", encoding="utf-8")
    git(mine, "fetch", "-q")

    assert sync.fast_forward_to_upstream(_behind(mine)) is True

    assert not (mine / handoff).exists(), "遠端的版本(已移走)留在原位"
    copies = note_merge.conflict_copies(mine)
    assert len(copies) == 1 and copies[0].startswith("memory/handoff/line.conflict-this-host-")
    assert "local step" in _lines(mine / copies[0])
    assert (mine / "memory/handoff/archive/line.md").is_file()


def test_a_settings_file_under_memory_is_copied_not_unioned(machines) -> None:
    """Union is for markdown; a merged TOML or JSON would be silently broken."""
    mine, other = machines
    path = "memory/autopush-schedule/this-host.toml"
    _other_commits(other, path, "hour = 4\nminute = 10\n")
    git(mine, "pull", "-q")
    _other_commits(other, path, "hour = 4\nminute = 20\n")
    (mine / path).write_text("hour = 4\nminute = 30\n", encoding="utf-8")
    git(mine, "fetch", "-q")

    assert sync.fast_forward_to_upstream(_behind(mine)) is True

    assert (mine / path).read_text(encoding="utf-8") == "hour = 4\nminute = 20\n"
    copies = note_merge.conflict_copies(mine)
    assert [Path(c).name.startswith("this-host.conflict-this-host-") for c in copies] == [True]
    assert (mine / copies[0]).read_text(encoding="utf-8") == "hour = 4\nminute = 30\n"


def test_a_tool_setting_overlap_still_refuses_and_keeps_every_edit(machines, capsys) -> None:
    mine, other = machines
    (other / "claude/settings.json").write_text('{"a": 1}\n', encoding="utf-8")
    (other / TOPIC).write_text(_insert_row(TABLE, OTHER_ROW), encoding="utf-8")
    git(other, "commit", "-qam", "both")
    git(other, "push", "-q", "origin", "main")
    (mine / "claude/settings.json").write_text('{"b": 2}\n', encoding="utf-8")
    local = _insert_row(TABLE, MINE_ROW)
    (mine / TOPIC).write_text(local, encoding="utf-8")
    git(mine, "fetch", "-q")
    head = git(mine, "rev-parse", "HEAD")

    assert sync.fast_forward_to_upstream(_behind(mine)) is False

    assert git(mine, "rev-parse", "HEAD") == head
    assert (mine / "claude/settings.json").read_text(encoding="utf-8") == '{"b": 2}\n'
    assert (mine / TOPIC).read_text(encoding="utf-8") == local
    assert not note_merge.journal_dir(mine).exists()
    out = capsys.readouterr().out
    assert "claude/settings.json" in out and TOPIC not in out.split("pull 取消")[-1]


def test_an_identical_untracked_file_steps_aside_next_to_an_overlapping_note(machines) -> None:
    """remote-control.json identical on both sides only failed because a note overlapped too."""
    mine, other = machines
    rc = "claude/remote-control.json"
    (other / rc).write_text('{"remote_control": "always"}\n', encoding="utf-8")
    (other / TOPIC).write_text(_insert_row(TABLE, OTHER_ROW), encoding="utf-8")
    git(other, "add", ".")
    git(other, "commit", "-qm", "both")
    git(other, "push", "-q", "origin", "main")
    (mine / rc).write_text('{"remote_control": "always"}\n', encoding="utf-8")
    (mine / TOPIC).write_text(_insert_row(TABLE, MINE_ROW), encoding="utf-8")
    git(mine, "fetch", "-q")

    assert sync.fast_forward_to_upstream(_behind(mine)) is True

    assert git(mine, "status", "--porcelain", "--", rc) == ""
    _assert_both_rows(mine / TOPIC)


def test_the_merge_attribute_is_local_and_only_for_notes(machines) -> None:
    mine, _ = machines
    note_merge.ensure_union_attributes(mine)
    note_merge.ensure_union_attributes(mine)

    attributes = Path(git(mine, "rev-parse", "--absolute-git-dir")) / "info/attributes"
    assert attributes.read_text(encoding="utf-8").count("merge=union") == 1
    assert git(mine, "check-attr", "merge", "--", TOPIC).endswith("union")
    assert git(mine, "check-attr", "merge", "--", "memory/a.toml").endswith("unspecified")
    assert git(mine, "check-attr", "merge", "--", "claude/CLAUDE.md").endswith("unspecified")
    assert git(mine, "status", "--porcelain") == "", "不進版本庫,不會被推到別台"


# ─── nightly catch-up and memory push ────────────────────────


def test_the_nightly_catch_up_merges_one_note_both_machines_edited(machines) -> None:
    mine, other = machines
    _both_insert_a_row(mine, other)

    assert autopush._catch_up() is True

    assert _behind(mine) == 0
    _assert_both_rows(mine / TOPIC)
    assert git(mine, "stash", "list") == ""


def test_committed_notes_ahead_and_behind_rebase_through_the_union(machines) -> None:
    """A push that committed but lost the race leaves a local commit on the same note."""
    mine, other = machines
    _other_commits(other, TOPIC, _insert_row(TABLE, OTHER_ROW))
    (mine / TOPIC).write_text(_insert_row(TABLE, MINE_ROW), encoding="utf-8")
    git(mine, "commit", "-qam", "mine")
    git(mine, "fetch", "-q")

    assert autopush._catch_up() is True

    assert _behind(mine) == 0
    _assert_both_rows(mine / TOPIC)


def test_a_memory_push_behind_on_the_same_note_merges_and_pushes(
    machines, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mine, other = machines
    _both_insert_a_row(mine, other)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory") == 0

    pushed = git(mine, "show", f"origin/main:{TOPIC}") + "\n"
    assert MINE_ROW in pushed and OTHER_ROW in pushed


# ─── interrupted runs ────────────────────────────────────────


class _Killed(BaseException):
    """A kill the process does not survive: nothing after it runs, not even finally."""


def _kill_at(patch: pytest.MonkeyPatch, name: str, after: int = 0) -> None:
    real = getattr(note_merge, name)
    calls = {"n": 0}

    def dying(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > after:
            raise _Killed
        return real(*args, **kwargs)

    patch.setattr(note_merge, name, dying)
    # 被 kill 的行程不會跑任何清理:把收尾也換成什麼都不做
    patch.setattr(note_merge, "_cleanup_after_error", lambda root: None)


def _two_overlapping_notes(mine: Path, other: Path) -> "tuple[str, str]":
    second = "memory/topics/second.md"
    (other / second).write_text("# Second\nshared\n", encoding="utf-8")
    git(other, "add", ".")
    git(other, "commit", "-qm", "second")
    git(other, "push", "-q", "origin", "main")
    git(mine, "pull", "-q")
    (other / TOPIC).write_text(_insert_row(TABLE, OTHER_ROW), encoding="utf-8")
    (other / second).write_text("# Second\nshared\nother line\n", encoding="utf-8")
    git(other, "commit", "-qam", "both notes")
    git(other, "push", "-q", "origin", "main")
    (mine / TOPIC).write_text(_insert_row(TABLE, MINE_ROW), encoding="utf-8")
    (mine / second).write_text("# Second\nshared\nmine line\n", encoding="utf-8")
    git(mine, "fetch", "-q")
    return TOPIC, second


def _assert_nothing_lost(mine: Path, second: str) -> None:
    every = []
    for path in [TOPIC, second, *note_merge.conflict_copies(mine)]:
        if (mine / path).is_file():
            every.extend(_lines(mine / path))
    for line in (MINE_ROW.strip(), "mine line"):
        assert line in every, (line, every)
    assert not note_merge.journal_dir(mine).exists()


@pytest.mark.parametrize(("step", "after"), [
    ("_reset_path", 0),     # 日誌寫好、一則都還沒還原就被砍
    ("_reset_path", 1),     # 還原到一半
    ("_write_atomic", 0),   # 已接上遠端、合併還沒寫
    ("_write_atomic", 1),   # 合併寫了一則
    ("_save_manifest", 1),  # 合併寫好、日誌還沒劃掉那一則
])
def test_a_killed_pull_loses_no_line_on_the_next_run(
    machines, monkeypatch: pytest.MonkeyPatch, step: str, after: int,
) -> None:
    mine, other = machines
    _, second = _two_overlapping_notes(mine, other)
    with monkeypatch.context() as kill, pytest.raises(_Killed):
        _kill_at(kill, step, after)
        sync.fast_forward_to_upstream(_behind(mine))
    assert note_merge.journal_dir(mine).is_dir(), "本機內容要留在日誌裡等下一次"

    # 下一次任何同步(這裡是 pull 的檢查)先把上次沒做完的收好
    sync._pull_preflight()

    _assert_nothing_lost(mine, second)
    if step == "_save_manifest":
        assert note_merge.conflict_copies(mine) == [], "看得出本機的行都在,就不必多一份副本"
    if step != "_reset_path":
        # 已經接上遠端:遠端那邊的內容也要在
        lines = _lines(mine / TOPIC) + _lines(mine / second)
        assert OTHER_ROW.strip() in lines and "other line" in lines


def _killed_after_the_fast_forward(mine: Path, other: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    _, second = _two_overlapping_notes(mine, other)
    with monkeypatch.context() as kill, pytest.raises(_Killed):
        _kill_at(kill, "_write_atomic", 0)
        sync.fast_forward_to_upstream(_behind(mine))
    assert _behind(mine) == 0 and note_merge.journal_dir(mine).is_dir()
    return second


def test_the_next_memory_push_finishes_a_killed_merge_and_sends_both_sides(
    machines, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mine, other = machines
    second = _killed_after_the_fast_forward(mine, other, monkeypatch)
    patch_push(monkeypatch, "confirm_prompt", lambda prompt: True)

    assert push.do_push("memory") == 0

    _assert_nothing_lost(mine, second)
    pushed = git(mine, "show", f"origin/main:{TOPIC}") + git(mine, "show", f"origin/main:{second}")
    for line in (MINE_ROW.strip(), OTHER_ROW.strip(), "mine line", "other line"):
        assert line in pushed


def test_the_next_nightly_run_finishes_a_killed_merge(
    machines, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mine, other = machines
    second = _killed_after_the_fast_forward(mine, other, monkeypatch)
    monkeypatch.setattr(autopush, "memory_dir", lambda: mine / "memory")

    assert autopush.decide().push is True

    _assert_nothing_lost(mine, second)
    lines = _lines(mine / TOPIC) + _lines(mine / second)
    assert OTHER_ROW.strip() in lines and "other line" in lines


def test_a_ctrl_c_during_the_fast_forward_puts_the_notes_back(machines, monkeypatch) -> None:
    mine, other = machines
    _both_insert_a_row(mine, other)
    local = (mine / TOPIC).read_text(encoding="utf-8")
    real = sync._run_repo_git

    def interrupted(*args, **kwargs):
        if args[:1] == ("merge",):
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(sync, "_run_repo_git", interrupted)

    with pytest.raises(KeyboardInterrupt):
        sync.fast_forward_to_upstream(_behind(mine))

    assert (mine / TOPIC).read_text(encoding="utf-8") == local
    assert not note_merge.journal_dir(mine).exists()


# ─── reporting ───────────────────────────────────────────────


def test_conflict_copies_are_announced_at_session_start(machines, monkeypatch, capsys) -> None:
    from ai_config import memory_hooks

    mine, _ = machines
    copy = mine / "memory/topics/a.conflict-gpu-20261211.md"
    copy.write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(note_merge, "SCRIPT_DIR", mine)

    memory_hooks._announce_conflict_copies({"hook_event_name": "SessionStart"})

    out = capsys.readouterr().out
    assert "memory/topics/a.conflict-gpu-20261211.md" in out


def test_a_conflict_copy_is_neither_a_live_handoff_nor_index_drift(machines, tmp_path) -> None:
    from ai_config.memory_index import index_drift

    mine, _ = machines
    (mine / "memory/topics/a.md").write_text("a\n", encoding="utf-8")
    (mine / "memory/MEMORY.md").write_text("- [a](topics/a.md) — a\n", encoding="utf-8")
    (mine / "memory/topics/a.conflict-gpu-20261211.md").write_text("b\n", encoding="utf-8")

    assert index_drift(mine / "memory/MEMORY.md", "topics") == (["source-evaluation.md"], [], [])
    assert note_merge.is_conflict_copy("line.conflict-gpu-20261211-2.md")
    assert not note_merge.is_conflict_copy("conflict-notes.md")


def test_a_conflict_copy_of_a_schedule_claim_is_not_a_machine(machines, monkeypatch) -> None:
    from ai_config import schedule_table

    mine, _ = machines
    folder = mine / "memory/autopush-schedule"
    folder.mkdir(parents=True)
    monkeypatch.setattr(schedule_table, "table_dir", lambda: folder)
    (folder / "gpu.toml").write_text('host = "gpu"\nslot = "04:10"\n', encoding="utf-8")
    (folder / "gpu.conflict-gpu-20261211.toml").write_text(
        'host = "gpu"\nslot = "04:20"\n', encoding="utf-8")
    (folder / "zz.conflict-gpu-20261211.toml").write_text(
        'host = "gpu"\nslot = "04:30"\n', encoding="utf-8")

    assert str(schedule_table.load().hosts["gpu"]) == "04:10"


@pytest.mark.parametrize("host", ["工作站", "büro-pc", "DESKTOP-CAO4ENQ", "..."])
def test_a_conflict_copy_is_recognised_whatever_the_host_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str,
) -> None:
    """Review 1.0.180: a Chinese host name kept its letters and the copy was not recognised."""
    monkeypatch.setattr(note_merge, "host_name", lambda: host)

    copy = note_merge._copy_path(tmp_path, "memory/topics/note.md")

    assert note_merge.is_conflict_copy(copy.name), copy.name


def test_a_refused_fast_forward_still_reports_what_settle_did(machines, monkeypatch) -> None:
    """Review 1.0.180: the put-back after a refused pull dropped its result, copies included."""
    mine, other = machines
    (other / "claude/settings.json").write_text('{"a": 1}\n', encoding="utf-8")
    (other / TOPIC).write_text(_insert_row(TABLE, OTHER_ROW), encoding="utf-8")
    git(other, "commit", "-qam", "both")
    git(other, "push", "-q", "origin", "main")
    (mine / "claude/settings.json").write_text('{"b": 2}\n', encoding="utf-8")
    (mine / TOPIC).write_text(_insert_row(TABLE, MINE_ROW), encoding="utf-8")
    git(mine, "fetch", "-q")
    reported: list = []
    monkeypatch.setattr(note_merge, "report", reported.append)

    assert sync.fast_forward_to_upstream(_behind(mine)) is False

    assert len(reported) == 1
    assert not reported[0].merged
