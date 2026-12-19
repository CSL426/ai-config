"""交接是每條工作線各一份;日誌解決不了「我這條線做到哪」。"""

import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_config import handoff, memory_paths


def _rewrite(path: Path, edit: "Callable[[str], str]") -> None:
    """Edit a note the way the module would, keeping its line endings.

    Path.write_text translates "\\n" to CRLF on Windows, and the field
    regex is anchored with $, so a stray "\\r" makes every field read as
    missing and the note parses as if it were empty.
    """
    with path.open(encoding="utf-8", newline="") as handle:
        text = handle.read()
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(edit(text))


@pytest.fixture
def notebook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "memory"
    root.mkdir(parents=True)
    monkeypatch.setattr(memory_paths, "memory_dir", lambda: root)
    monkeypatch.setattr(handoff, "memory_dir", lambda: root)
    monkeypatch.setattr(
        handoff, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t")
    )
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")
    # 歸檔時間讀 config.json 的 memory_*;這台機器的設定不能影響結果
    monkeypatch.setenv("AI_CONFIG_CONFIG", str(tmp_path / "config.json"))
    return root


def test_a_thread_is_written_and_read_back(notebook: Path) -> None:
    handoff.write("記憶改善", "做到一半,下一步是測試")

    notes = handoff.load_all()

    assert [n.thread for n in notes] == ["記憶改善"]
    assert notes[0].state == handoff.OPEN
    assert notes[0].body == "做到一半,下一步是測試"


def test_chinese_thread_names_stay_distinct(notebook: Path) -> None:
    # 中文若被濾成同一個 fallback,幾條線會互相覆蓋
    handoff.write("記憶改善", "第一條")
    handoff.write("GUI 改版", "第二條")

    assert sorted(n.thread for n in handoff.load_all()) == ["GUI 改版", "記憶改善"]


def test_picking_up_closes_the_thread_and_records_who(notebook: Path) -> None:
    handoff.write("記憶改善", "內容")

    note = handoff.claim("記憶改善")

    assert note.state == handoff.DONE
    assert note.claimed_by == "session-one"
    assert handoff.load_all()[0].state == handoff.DONE


def test_a_second_pickup_is_told_who_took_it(
    notebook: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 接走就結案;第二個人要的不是同一份筆記,是知道誰在做
    handoff.write("記憶改善", "內容")
    handoff.claim("記憶改善")

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    with pytest.raises(ValueError, match="已經被 session 接走"):
        handoff.claim("記憶改善")


def test_a_note_held_under_the_old_rules_can_be_picked_up(
    notebook: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 舊版的「持有中」多半是早就結束的 session 留下的
    handoff.write("舊的", "內容")
    path = handoff.handoff_dir() / "舊的.md"
    text = path.read_text(encoding="utf-8").replace("state: open", "state: claimed")
    path.write_text(text + "", encoding="utf-8")
    assert handoff.load_all()[0].state == handoff.OPEN

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    assert handoff.claim("舊的").claimed_by == "session-two"


def test_done_takes_it_off_the_pile(notebook: Path) -> None:
    handoff.write("記憶改善", "內容")

    assert handoff.done("記憶改善").state == handoff.DONE


def test_writing_again_reopens_the_thread(notebook: Path) -> None:
    handoff.write("記憶改善", "第一版")
    handoff.claim("記憶改善")

    note = handoff.write("記憶改善", "第二版")

    assert note.state == handoff.OPEN
    assert note.claimed_by == ""
    assert note.body == "第二版"


def test_empty_thread_or_body_is_refused(notebook: Path) -> None:
    with pytest.raises(ValueError):
        handoff.write("  ", "有內容")
    with pytest.raises(ValueError):
        handoff.write("有名稱", "   ")


def test_claiming_something_absent_says_so(notebook: Path) -> None:
    with pytest.raises(ValueError, match="沒有這則交接"):
        handoff.claim("不存在")


def test_only_this_project_is_listed(notebook: Path) -> None:
    handoff.write("本專案", "內容")

    assert [n.thread for n in handoff.load_all("o--r")] == ["本專案"]
    assert handoff.load_all("別的專案") == []


def test_a_malformed_file_is_skipped_not_fatal(notebook: Path) -> None:
    handoff.handoff_dir().mkdir(parents=True, exist_ok=True)
    (handoff.handoff_dir() / "broken.md").write_text("沒有 frontmatter\n")
    handoff.write("好的", "內容")

    assert [n.thread for n in handoff.load_all()] == ["好的"]


def test_the_hint_quotes_a_name_with_spaces(
    notebook: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 提示是給人照著貼的:名稱有空格卻沒引號,貼上去會被拆成多個參數
    from ai_config.commands import memory_handoff

    assert memory_handoff._handoff(["write", "含 空格 的線", "內容"]) == 0
    assert "'含 空格 的線'" in capsys.readouterr().out


def test_listing_takes_another_projects_path(
    notebook: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ai_config.commands import memory as command

    other = tmp_path / "other-project"
    other.mkdir()

    def by_path(cwd: "Path | None" = None) -> memory_paths.ProjectKey:
        name = "other--repo" if cwd == other else "o--r"
        return memory_paths.ProjectKey(name, True, "t")

    monkeypatch.setattr(memory_paths, "project_key", by_path)
    monkeypatch.setattr(handoff, "project_key", by_path)
    handoff.write("本線", "這裡的進度")
    handoff.write("別線", "那邊的進度", cwd=other)

    assert command.run_memory(["handoff", "list"]) == 0
    here = capsys.readouterr().out
    assert command.run_memory(["handoff", "list", str(other)]) == 0
    there = capsys.readouterr().out
    assert "本線" in here and "別線" not in here
    assert "別線" in there and "本線" not in there


def test_listing_a_missing_path_is_refused(notebook: Path, tmp_path: Path) -> None:
    from ai_config.commands import memory as command

    assert command.run_memory(["handoff", "list", str(tmp_path / "nope")]) == 1


def test_a_finished_thread_leaves_the_pickup_list(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """list answers "what can I take", so a closed thread is noise there.

    One sat in the list for three days after being closed, and every
    session had to work out which of the two was still alive.
    """
    from ai_config.commands import memory as command

    # list 問的是 memory.project_key;fixture 只換了 handoff 那邊的
    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("還在做的", "進行中")
    handoff.write("做完的", "已結束")
    handoff.done("做完的")

    assert command.run_memory(["handoff", "list"]) == 0
    listed = capsys.readouterr().out

    assert "還在做的" in listed
    assert "做完的" not in listed
    # 紀錄本身留著,只是不再擋在待接清單裡
    assert {n.thread for n in handoff.load_all("o--r")} == {"還在做的", "做完的"}


def test_a_finished_thread_cannot_be_claimed(notebook: Path) -> None:
    """Claiming a closed thread used to resurrect it into the pickup list.

    A session that misread the list marker went to claim a thread that
    had been finished three days earlier; nothing stopped it, and the
    note came back as live work with the wrong holder on it.
    """
    handoff.write("做完的", "內容")
    handoff.done("做完的")

    with pytest.raises(ValueError, match="已結束"):
        handoff.claim("做完的")

    assert [n.state for n in handoff.load_all()] == [handoff.DONE]


def test_created_survives_a_rewrite(notebook: Path) -> None:
    """updated moves with every touch, so alone it cannot say how old a thread is.

    A thread sat in the list for three days; the only timestamp on it
    was the one `done` had just rewritten.
    """
    first = handoff.write("長命線", "第一版").created

    handoff.claim("長命線")
    handoff.write("長命線", "第二版")
    note = handoff.done("長命線")

    # 時間戳只到秒,同一秒內跑完的話 updated 會等於 created;
    # 這裡要問的是 created 有沒有被後續的寫入蓋掉
    assert note.created == first
    assert note.updated >= first


def test_an_older_note_without_created_falls_back(notebook: Path) -> None:
    """Notes written before the field exists must still load."""
    handoff.write("舊的", "內容")
    path = handoff.handoff_dir() / "舊的.md"
    _rewrite(path, lambda text: text.replace("created: ", "legacy: ", 1))

    note = handoff.load_all()[0]

    assert note.created == note.updated


def test_the_list_says_how_long_a_thread_has_waited(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """"Opened three days ago" is the reason to pick it up; updated cannot say it."""
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("放很久的", "內容")
    path = handoff.handoff_dir() / "放很久的.md"
    _rewrite(path, lambda text: re.sub(r"created: \d{4}", "created: 2020", text, count=1))

    assert command.run_memory(["handoff", "list"]) == 0

    assert "天前" in capsys.readouterr().out


def test_list_shows_when_an_old_thread_was_last_rewritten(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A handoff written just now must not read as a days-old leftover."""
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("剛改寫的舊線", "第一版")
    path = handoff.handoff_dir() / "剛改寫的舊線.md"
    _rewrite(path, lambda text: re.sub(r"created: \d{4}", "created: 2020", text, count=1))
    handoff.write("剛改寫的舊線", "第二版")

    assert command.run_memory(["handoff", "list"]) == 0

    assert "天前開的,剛更新" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("created", "updated", "expected"),
    [
        ("2026-11-02T00:00:00Z", "2026-11-02T00:00:00Z", ""),
        ("2026-10-29T12:00:00Z", "2026-10-29T12:00:00Z", "4 天前開的"),
        ("2026-10-31T12:00:00Z", "2026-11-02T09:00:00Z", "2 天前開的,3 小時前更新"),
        ("2026-10-29T12:00:00Z", "2026-10-31T11:00:00Z", "4 天前開的,2 天前更新"),
        ("2026-10-29T10:00:00Z", "2026-10-29T11:00:00Z", "4 天前開的,4 天前更新"),
    ],
)
def test_age_text(
    monkeypatch: pytest.MonkeyPatch, created: str, updated: str, expected: str,
) -> None:
    fixed = datetime(2026, 11, 2, 12, 0, 0, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr(handoff, "datetime", Clock)
    note = handoff.Handoff(
        path=Path("x.md"), thread="x", project="", state=handoff.OPEN, author="",
        claimed_by="", session_name="", claimed_name="", created=created,
        updated=updated, body="",
    )

    assert handoff.age_text(note) == expected


def test_a_note_with_windows_line_endings_still_loads(notebook: Path) -> None:
    """The directory syncs to a Windows machine, which can hand back CRLF.

    The field regex anchors on $, so a trailing "\\r" left every field
    reading as missing: the note vanished from the list and claiming it
    reported the file as malformed.
    """
    handoff.write("跨平台線", "內容")
    path = handoff.handoff_dir() / "跨平台線.md"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))

    notes = handoff.load_all()

    assert [n.thread for n in notes] == ["跨平台線"]
    assert notes[0].state == handoff.OPEN
    assert notes[0].body == "內容"


def test_an_empty_field_does_not_swallow_the_next_line(notebook: Path) -> None:
    """A note written outside a session has "author:" with nothing after it.

    The field pattern let whitespace cross the newline, so author read as
    "created: <date>", and done() wrote that back as a corrupt header.
    """
    handoff.write("無人署名", "內容")
    path = handoff.handoff_dir() / "無人署名.md"
    _rewrite(path, lambda text: re.sub(r"author: .*\n", "author: \n", text))

    handoff.done("無人署名")
    note = handoff.load_all()[0]

    assert note.author == ""
    assert note.created.startswith("20")
    assert "author: created:" not in path.read_text(encoding="utf-8")


def test_free_text_is_still_accepted(notebook: Path) -> None:
    """The template is a suggestion; seven notes predate it."""
    note = handoff.write("舊式的", "就是一段話,沒有標題")

    assert note.body == "就是一段話,沒有標題"


def test_the_list_surfaces_what_is_left(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Next is the line a session picking this up needs first."""
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("有格式的", "## Goal\n做完 X\n\n## Next\n- 補上聲紋註冊\n- 調 bitrate")

    assert command.run_memory(["handoff", "list"]) == 0

    listed = capsys.readouterr().out
    assert "補上聲紋註冊" in listed


def test_a_note_without_headings_lists_as_before(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("沒標題的", "第一行就是摘要\n後面還有別的")

    assert command.run_memory(["handoff", "list"]) == 0

    assert "第一行就是摘要" in capsys.readouterr().out


def _age_note(path: Path, field: str, days: int) -> None:
    """Backdate one timestamp field, the way a note left sitting would look."""
    from datetime import UTC, datetime, timedelta

    stamp = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _rewrite(path, lambda text: re.sub(
        rf"^{field}: .*$", f"{field}: {stamp}", text, count=1, flags=re.MULTILINE
    ))


def test_a_thread_nobody_touched_is_flagged_as_stale(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An abandoned thread lists exactly like one written an hour ago.

    One sat open for four days while the work in it shipped elsewhere;
    it still read as pickup work, and the version it was waiting on was
    fifteen releases back.
    """
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("放很久的", "內容")
    _age_note(handoff.handoff_dir() / "放很久的.md", "updated", 4)

    assert command.run_memory(["handoff", "list"]) == 0

    assert "可能已過期" in capsys.readouterr().out


def test_a_thread_touched_today_is_not_flagged(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("剛寫的", "內容")

    assert command.run_memory(["handoff", "list"]) == 0

    assert "可能已過期" not in capsys.readouterr().out


def test_a_shortened_id_does_not_end_mid_segment() -> None:
    """A blind slice left "session-", which reads as a truncated word.

    Real ids are uuids and cut cleanly at the first segment; the stub
    only showed up on the shorter ids used in tests and logs.
    """
    assert handoff.short_id("d4b49a91-38e2-4f31-900a-24d0ae63b153") == "d4b49a91"
    assert handoff.short_id("session-one") == "session"
    assert handoff.short_id("abc") == "abc"


def test_a_thread_done_long_enough_is_archived(notebook: Path) -> None:
    """Finished threads stay as a record, but not in the working directory.

    They are never listed again, so they only make the directory harder
    to scan and slower to load. Archiving keeps the record and takes it
    out of the way.
    """
    handoff.write("做完很久的", "內容")
    handoff.done("做完很久的")
    _age_note(handoff.handoff_dir() / "做完很久的.md", "updated", 40)

    moved = handoff.archive_finished()

    assert moved == ["做完很久的"]
    assert not (handoff.handoff_dir() / "做完很久的.md").exists()
    assert (handoff.archive_dir() / "做完很久的.md").is_file()


def test_a_recently_finished_thread_stays_put(notebook: Path) -> None:
    """Closing a thread and changing your mind happens the same day."""
    handoff.write("剛做完的", "內容")
    handoff.done("剛做完的")

    assert handoff.archive_finished() == []
    assert (handoff.handoff_dir() / "剛做完的.md").is_file()


def test_open_and_claimed_threads_are_kept_while_they_move(notebook: Path) -> None:
    """Age is measured from the last touch, so a thread in use never goes."""
    handoff.write("放著沒做的", "內容")
    _age_note(handoff.handoff_dir() / "放著沒做的.md", "created", 90)
    handoff.write("認領著的", "內容")
    handoff.claim("認領著的")
    _age_note(handoff.handoff_dir() / "認領著的.md", "created", 90)

    assert handoff.archive_finished() == []
    assert len(list(handoff.handoff_dir().glob("*.md"))) == 2


def test_an_archived_thread_leaves_the_listing(notebook: Path) -> None:
    """load_all reads the working directory, so archiving must remove it there."""
    handoff.write("歸檔的", "內容")
    handoff.done("歸檔的")
    _age_note(handoff.handoff_dir() / "歸檔的.md", "updated", 40)

    handoff.archive_finished()

    assert handoff.load_all() == []


def test_archiving_does_not_overwrite_an_older_record(notebook: Path) -> None:
    """A thread name can come back; the archived record must survive it.

    Threads are named by hand and reused ("收尾", "release"), so a
    straight move would silently drop whichever record moved first.
    """
    handoff.write("同名的", "第一次")
    handoff.done("同名的")
    _age_note(handoff.handoff_dir() / "同名的.md", "updated", 40)
    handoff.archive_finished()

    handoff.write("同名的", "第二次")
    handoff.done("同名的")
    _age_note(handoff.handoff_dir() / "同名的.md", "updated", 40)
    handoff.archive_finished()

    kept = sorted(p.read_text(encoding="utf-8") for p in handoff.archive_dir().glob("*.md"))
    assert len(kept) == 2
    assert any("第一次" in text for text in kept)
    assert any("第二次" in text for text in kept)


def test_listing_archives_what_is_long_finished(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Archiving has to run by itself; nobody remembers a cleanup command."""
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("陳年舊事", "內容")
    handoff.done("陳年舊事")
    _age_note(handoff.handoff_dir() / "陳年舊事.md", "updated", 40)
    handoff.write("還在做的", "內容")

    assert command.run_memory(["handoff", "list"]) == 0

    capsys.readouterr()
    assert (handoff.archive_dir() / "陳年舊事.md").is_file()
    assert not (handoff.handoff_dir() / "陳年舊事.md").exists()


def test_a_broken_archive_does_not_break_the_listing(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The list is what the session needs; tidying failing must not hide it."""
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )

    def refuse(*args: object, **kwargs: object) -> list[str]:
        raise OSError("read-only filesystem")

    monkeypatch.setattr(handoff, "archive_finished", refuse)
    handoff.write("還在做的", "進度")

    assert command.run_memory(["handoff", "list"]) == 0

    assert "還在做的" in capsys.readouterr().out


def test_archiving_says_what_it_moved(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """These files are versioned, so a silent move becomes an unexplained rename."""
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("陳年舊事", "內容")
    handoff.done("陳年舊事")
    _age_note(handoff.handoff_dir() / "陳年舊事.md", "updated", 40)
    handoff.write("還在做的", "內容")

    assert command.run_memory(["handoff", "list"]) == 0

    assert "陳年舊事" in capsys.readouterr().out


def test_the_summary_does_not_keep_half_a_bold_marker() -> None:
    """Next items are written as "1. **Do X**。rest"; the list showed "Do X**".

    Only the leading asterisks were stripped, so every bolded item ended
    in a stray "**" — reported from another project's session list.
    """
    body = "## Next\n1. **優先：push 並開 PR。** 五個 commit 還在本機。\n"

    line = handoff.summary(body)

    assert "**" not in line
    assert "優先：push 並開 PR" in line


def test_the_fallback_summary_skips_headings() -> None:
    """A note opening with its own heading listed as "## 這條線在做什麼".

    Without a Next or Unknowns section the list falls back to the first
    line, and the first line was the heading — which says nothing.
    """
    body = "## 這條線在做什麼\n\n追 MVP114 的 KPI 差異\n"

    assert handoff.summary(body) == "追 MVP114 的 KPI 差異"


@pytest.fixture
def named(notebook: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Claude Code's own record of this session, naming it."""
    import json

    sessions = tmp_path / "claude" / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setattr(handoff, "_sessions_dir", lambda: sessions)

    def name_it(session: str, name: str, pid: int = 100, cwd: "Path | None" = None) -> None:
        record = {"pid": pid, "sessionId": session, "name": name}
        if cwd is not None:
            record["cwd"] = str(cwd)
        (sessions / f"{pid}.json").write_text(json.dumps(record), encoding="utf-8")

    return name_it


def test_the_session_name_is_read_from_claude_code(named) -> None:
    named("session-one", "acg")

    assert handoff.session_name() == "acg"


def test_no_record_means_no_name(named, monkeypatch: pytest.MonkeyPatch) -> None:
    """The file is Claude Code's internal state; missing it must not break anything."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "someone-else")

    assert handoff.session_name() == ""


def test_writing_records_the_session_name(named) -> None:
    named("session-one", "acg")

    assert handoff.write("排程", "內容").session_name == "acg"


def test_a_session_picks_up_its_own_thread_without_being_told(
    named, monkeypatch: pytest.MonkeyPatch
) -> None:
    """handoff, /clear, pickup: the same session name on both ends.

    The name survives /clear while the session id does not, so the name
    is what says which thread this session left for itself.
    """
    named("session-one", "acg")
    handoff.write("排程", "我的")
    named("session-x", "other-session", pid=200)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-x")
    handoff.write("別人的", "不是我的")

    named("session-after-clear", "acg", pid=100)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-after-clear")
    [note] = handoff.claim_own()

    assert note.thread == "排程"
    assert note.claimed_by == "session-after-clear"
    # 接手的 session 名稱要留著,「被誰接走」才讀得懂
    assert note.claimed_name == "acg"


def test_without_a_matching_thread_claim_asks_for_a_name(named) -> None:
    named("session-one", "acg")

    with pytest.raises(ValueError, match="指定"):
        handoff.claim_own()


def test_every_thread_under_one_name_is_picked_up_together(named, monkeypatch: pytest.MonkeyPatch) -> None:
    """One wind-down wrote two topics; the session after /clear continues both.

    2026-11-23: one session wrote two threads in the same second, and every
    pickup stopped to ask which one, though the answer was always "both".
    """
    named("session-one", "acg")
    handoff.write("一", "內容一")
    handoff.write("二", "內容二")
    named("session-x", "別人", pid=200)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-x")
    handoff.write("別人的", "不是我的")

    named("session-after-clear", "acg", pid=100)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-after-clear")
    notes = handoff.claim_own()

    assert [note.thread for note in notes] == ["一", "二"]
    assert all(note.state == handoff.DONE and note.claimed_name == "acg" for note in notes)
    left = {n.thread for n in handoff.load_all() if n.state != handoff.DONE}
    assert left == {"別人的"}


def test_writing_a_second_thread_mentions_the_first(named) -> None:
    named("session-one", "acg")
    first = handoff.write("一", "內容")
    second = handoff.write("二", "內容")

    assert [n.thread for n in handoff.others_left_by_this_session(second)] == ["一"]
    assert [n.thread for n in handoff.others_left_by_this_session(first)] == ["二"]


def test_same_named_sessions_do_not_close_each_others_threads(
    named, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two sessions both called wifi: neither may close the other's thread."""
    named("session-one", "wifi")
    handoff.write("一", "內容")
    named("session-two", "wifi", pid=200)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.write("二", "內容")

    with pytest.raises(ValueError, match="不同 session"):
        handoff.claim_own()
    assert all(n.state != handoff.DONE for n in handoff.load_all())


def test_threads_written_in_one_second_keep_a_stable_order(named) -> None:
    named("session-one", "acg")
    for name in ("丙", "甲", "乙"):
        handoff.write(name, "內容")

    first = [n.thread for n in handoff.own_threads()]
    assert first == [n.thread for n in handoff.own_threads()]
    assert set(first) == {"甲", "乙", "丙"}


def test_claim_without_a_name_works_from_the_command_line(
    named, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ai_config.commands import memory as command

    named("session-one", "acg")
    handoff.write("排程", "## Next\n- 下一步")

    assert command.run_memory(["handoff", "claim"]) == 0

    assert "已接手:排程" in capsys.readouterr().out


def test_claim_prints_every_thread_it_picked_up(
    named, capsys: pytest.CaptureFixture[str]
) -> None:
    from ai_config.commands import memory as command

    named("session-one", "acg")
    assert command.run_memory(["handoff", "write", "一", "## Next\n- 甲"]) == 0
    assert "還有沒被接走的線" not in capsys.readouterr().out
    assert command.run_memory(["handoff", "write", "二", "## Next\n- 乙"]) == 0
    assert "還有沒被接走的線:一" in capsys.readouterr().out

    assert command.run_memory(["handoff", "claim"]) == 0

    out = capsys.readouterr().out
    assert "2 條線" in out
    assert out.index("════ 一 ════") < out.index("甲") < out.index("════ 二 ════") < out.index("乙")


def test_a_thread_nobody_touched_for_a_month_is_archived_too(notebook: Path) -> None:
    """Threads are picked up and handed off again, and never closed.

    The flow is handoff, /clear, pickup; nobody types `done`. Only closed
    threads were archived, so a finished or abandoned line stayed on the
    list for good, flagged stale forever.
    """
    handoff.write("被放掉的", "內容")
    handoff.claim("被放掉的")
    _age_note(handoff.handoff_dir() / "被放掉的.md", "updated", 40)
    handoff.write("還在做的", "內容")

    moved = handoff.archive_finished()

    assert moved == ["被放掉的"]
    assert [n.thread for n in handoff.load_all()] == ["還在做的"]


def test_a_thread_idle_for_a_week_stays_listed(notebook: Path) -> None:
    handoff.write("一週沒動", "內容")
    _age_note(handoff.handoff_dir() / "一週沒動.md", "updated", 7)

    assert handoff.archive_finished() == []


def test_the_hint_after_writing_points_at_pickup(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sessions repeat this line to the user verbatim.

    It named only the raw claim command, so a session told the user to
    type `acg memory handoff claim '...'` when /acg pickup, or just saying
    "接著做", does the same thing.
    """
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    from ai_config.commands import memory_handoff

    assert memory_handoff._handoff(["write", "排程", "內容"]) == 0

    out = capsys.readouterr().out
    assert "/acg pickup" in out
    assert out.index("/acg pickup") < out.index("memory handoff claim")


@pytest.fixture
def nested(named, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Issue #43: a workspace repository with another one cloned inside it."""
    workspace = tmp_path / "GL"
    inner = workspace / "elabasia"
    inner.mkdir(parents=True)

    def by_path(cwd: "Path | None" = None) -> memory_paths.ProjectKey:
        here = (cwd or Path.cwd()).resolve()
        name = "aswg--elabasia" if here == inner.resolve() else "csl426--gl"
        return memory_paths.ProjectKey(name, True, "t")

    monkeypatch.setattr(handoff, "project_key", by_path)
    monkeypatch.setattr(memory_paths, "project_key", by_path)
    named("session-one", "SC", cwd=workspace)
    return workspace, inner


def test_a_thread_belongs_to_where_the_session_started_not_where_its_shell_is(
    nested, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _workspace, inner = nested
    monkeypatch.chdir(inner)

    assert handoff.write("SQL 改寫", "內容").project == "csl426--gl"


def test_outside_a_session_the_shell_directory_still_decides(
    nested, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _workspace, inner = nested
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "")
    monkeypatch.chdir(inner)

    assert handoff.write("手動", "內容").project == "aswg--elabasia"


def test_claim_finds_this_sessions_thread_under_another_project(
    nested, named, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Written by an older acg from the inner repository; /clear started back in the workspace.

    claim said this session had left nothing, and pickup then took the one
    stale thread of the workspace instead.
    """
    from ai_config.commands import memory as command

    workspace, inner = nested
    handoff.write("SQL 改寫", "## Next\n- 驗證", cwd=inner)
    named("session-old", "另一人", pid=300, cwd=workspace)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-old")
    handoff.write("十四天前的線", "舊的")

    named("session-after-clear", "SC", cwd=workspace)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-after-clear")
    monkeypatch.chdir(workspace)

    assert command.run_memory(["handoff", "list"]) == 0
    listed = capsys.readouterr().out
    assert "十四天前的線" in listed
    assert "aswg--elabasia" in listed and "SQL" in listed

    assert command.run_memory(["handoff", "claim"]) == 0
    out = capsys.readouterr().out
    assert "已接手:SQL 改寫" in out and "aswg--elabasia" in out
    assert {n.thread for n in handoff.load_all() if n.state != handoff.DONE} == {"十四天前的線"}


def test_this_projects_thread_wins_over_one_elsewhere(nested) -> None:
    _workspace, inner = nested
    handoff.write("別處的", "內容", cwd=inner)
    handoff.write("這裡的", "內容")

    assert [n.thread for n in handoff.claim_own()] == ["這裡的"]


def test_threads_elsewhere_are_picked_up_together(nested, tmp_path: Path) -> None:
    _workspace, inner = nested
    handoff.write("一", "內容", cwd=inner)
    handoff.write("二", "內容", cwd=inner)

    assert {n.thread for n in handoff.claim_own()} == {"一", "二"}


def test_writing_says_which_project(nested, capsys: pytest.CaptureFixture[str]) -> None:
    from ai_config.commands import memory_handoff

    assert memory_handoff._handoff(["write", "線", "內容"]) == 0
    assert "csl426--gl" in capsys.readouterr().out


def test_writing_over_a_thread_someone_else_took_is_refused(
    notebook: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-10-28: the author rewrote a line nine seconds after Codex took it, reopening it."""
    handoff.write("LLM Wiki", "第一版")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("LLM Wiki")

    taken = handoff.load_all()[0]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")
    with pytest.raises(ValueError) as refused:
        handoff.write("LLM Wiki", "原作者的第二版")

    assert handoff.taker(taken) in str(refused.value)
    assert taken.updated in str(refused.value)
    kept = handoff.load_all()[0]
    assert kept.state == handoff.DONE and kept.claimed_by == "session-two"
    assert kept.body.strip() == "第一版"


def test_the_taker_writes_the_thread_again_when_it_stops(
    notebook: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handoff.write("LLM Wiki", "第一版")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("LLM Wiki")

    handoff.write("LLM Wiki", "接手後的進度")

    saved = handoff.load_all()[0]
    assert saved.state == handoff.OPEN and saved.body.strip() == "接手後的進度"


def test_force_overwrites_a_taken_thread(
    notebook: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handoff.write("LLM Wiki", "第一版")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("LLM Wiki")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")

    handoff.write("LLM Wiki", "硬蓋", force=True)

    saved = handoff.load_all()[0]
    assert saved.state == handoff.OPEN and saved.body.strip() == "硬蓋"


def test_a_leftover_global_force_does_not_open_a_taken_thread(
    notebook: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The GUI is one long process; an earlier command's --force must not carry over."""
    from ai_config import console

    handoff.write("LLM Wiki", "第一版")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("LLM Wiki")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")
    monkeypatch.setattr(console, "_FORCE", True)

    with pytest.raises(ValueError):
        handoff.write("LLM Wiki", "不該蓋過去")


def test_the_taker_after_clear_is_still_the_taker(
    notebook: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/clear gives a new session id but keeps the name; the taker hands back after one."""
    handoff.write("LLM Wiki", "第一版")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    monkeypatch.setattr(handoff, "session_name", lambda: "codex-llm")
    handoff.claim("LLM Wiki")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-three")

    handoff.write("LLM Wiki", "清空對話後的進度")

    assert handoff.load_all()[0].body.strip() == "清空對話後的進度"


def test_a_finished_thread_can_be_started_again(
    notebook: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handoff.write("LLM Wiki", "第一版")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("LLM Wiki")
    handoff.done("LLM Wiki")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")

    handoff.write("LLM Wiki", "新的一輪")

    assert handoff.load_all()[0].state == handoff.OPEN


def test_load_all_skips_corrupted_and_non_utf8_notes(notebook: Path) -> None:
    handoff.write("正常線", "內容")
    hdir = handoff.handoff_dir()
    (hdir / "bad_bytes.md").write_bytes(b"\xff\xfe\x00\x00\x80\x81")
    (hdir / "bad_text.md").write_text("這是沒有frontmatter的損壞檔案\n", encoding="utf-8")

    notes = handoff.load_all()
    assert len(notes) == 1
    assert notes[0].thread == "正常線"


def test_write_refuses_corrupted_note_without_force(notebook: Path) -> None:
    hdir = handoff.handoff_dir()
    hdir.mkdir(parents=True, exist_ok=True)
    (hdir / "壞掉的線.md").write_bytes(b"\xff\xfe\x00\x00\x80\x81")

    with pytest.raises(ValueError, match="交接格式不正確:壞掉的線"):
        handoff.write("壞掉的線", "不加force應該拒絕")

    # With force=True, it allows overwriting the corrupted note
    note = handoff.write("壞掉的線", "加force覆寫", force=True)
    assert note.thread == "壞掉的線"
    assert note.body.strip() == "加force覆寫"


def test_claim_and_done_refuse_corrupted_note(notebook: Path) -> None:
    hdir = handoff.handoff_dir()
    hdir.mkdir(parents=True, exist_ok=True)
    (hdir / "壞掉的線.md").write_bytes(b"\xff\xfe\x00\x00\x80\x81")

    with pytest.raises(ValueError, match="交接格式不正確:壞掉的線"):
        handoff.claim("壞掉的線")

    with pytest.raises(ValueError, match="交接格式不正確:壞掉的線"):
        handoff.done("壞掉的線")


def test_the_hint_points_to_restart_inside_herdr(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ai_config.commands import memory_handoff

    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    assert memory_handoff._handoff(["write", "線", "內容"]) == 0
    out = capsys.readouterr().out
    assert "memory handoff restart" in out
    assert "/acg pickup" not in out


def test_the_hint_keeps_pickup_outside_herdr(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ai_config.commands import memory_handoff

    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    assert memory_handoff._handoff(["write", "線", "內容"]) == 0
    assert "/acg pickup" in capsys.readouterr().out


def test_session_id_falls_back_to_ancestor_session_record(
    named, monkeypatch: pytest.MonkeyPatch,
) -> None:
    named("from-record", "acg", pid=4321)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(handoff.os, "getppid", lambda: 4321)

    assert handoff.session_id() == "from-record"

    # Explicitly empty env var still means "outside a session"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "")
    assert handoff.session_id() == ""


def test_claim_in_herdr_restarts_instead_of_claiming_own_thread_unnamed(
    named, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config import handoff_restart as hr
    from ai_config.commands import memory_handoff

    named("session-one", "acg")
    handoff.write("一", "## Next\n- 甲")
    handoff.write("二", "## Next\n- 乙")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    scheduled: list[str] = []
    monkeypatch.setattr(hr, "schedule", lambda thread="": scheduled.append(thread) or "w1:p1")

    assert memory_handoff._handoff(["claim"]) == 0
    out = capsys.readouterr().out
    assert scheduled == [""]
    assert "這一輪結束後會自動清空再接手" in out
    assert all(n.state == handoff.OPEN for n in handoff.load_all())


def test_claim_in_herdr_restarts_instead_of_claiming_own_named_thread(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config import handoff_restart as hr
    from ai_config.commands import memory_handoff

    handoff.write("GUI 改版", "## Next\n- 驗證")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    scheduled: list[str] = []
    monkeypatch.setattr(hr, "schedule", lambda thread="": scheduled.append(thread) or "w1:p1")

    assert memory_handoff._handoff(["claim", "GUI 改版"]) == 0
    out = capsys.readouterr().out
    assert scheduled == ["GUI 改版"]
    assert "這一輪結束後會自動清空再接手" in out
    assert handoff.load_all()[0].state == handoff.OPEN


def test_claim_in_herdr_after_clear_claims_normally(
    named, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config import handoff_restart as hr
    from ai_config.commands import memory_handoff

    named("session-one", "acg")
    handoff.write("排程", "## Next\n- 接手")
    named("session-after-clear", "acg", pid=100)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-after-clear")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.setattr(hr, "schedule", lambda thread="": pytest.fail("should not restart"))

    assert memory_handoff._handoff(["claim"]) == 0
    out = capsys.readouterr().out
    assert "已接手:排程" in out
    assert "/clear" not in out
    assert handoff.load_all()[0].state == handoff.DONE


def test_claim_in_herdr_for_another_sessions_named_thread_claims_normally(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config import handoff_restart as hr
    from ai_config.commands import memory_handoff

    handoff.write("別人的線", "## Next\n- 做完")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.setattr(hr, "schedule", lambda thread="": pytest.fail("should not restart"))

    assert memory_handoff._handoff(["claim", "別人的線"]) == 0
    out = capsys.readouterr().out
    assert "已接手:別人的線" in out
    assert handoff.load_all()[0].state == handoff.DONE


def test_claim_in_herdr_detects_self_authored_via_session_record_or_herdr_agent(
    named, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_config import handoff_restart as hr
    from ai_config.commands import memory_handoff

    named("sess-live", "acg", pid=5555)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-live")
    handoff.write("線A", "## Next\n- 繼續")

    # 1) Unset env -> discovered from sessions/<ppid>.json
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(handoff.os, "getppid", lambda: 5555)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    scheduled: list[str] = []
    monkeypatch.setattr(hr, "schedule", lambda thread="": scheduled.append(thread) or "w1:p1")

    assert memory_handoff._handoff(["claim", "線A"]) == 0
    assert scheduled == ["線A"]

    # 2) Neither env nor ancestor record -> falls back to herdr agent_session
    monkeypatch.setattr(handoff.os, "getppid", lambda: 99999)
    monkeypatch.setattr(
        hr, "_agent", lambda pane: {"agent": "claude", "agent_session": {"value": "sess-live"}},
    )
    scheduled.clear()
    assert memory_handoff._handoff(["claim", "線A"]) == 0
    assert scheduled == ["線A"]
    assert handoff.load_all()[0].state == handoff.OPEN


def test_claim_in_herdr_leaves_thread_open_when_schedule_fails(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config import handoff_restart as hr
    from ai_config.commands import memory_handoff

    handoff.write("線B", "## Next\n- 繼續")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")

    def fail(thread: str = "") -> str:
        raise hr.RestartError("窗格 w1:p1 已經排了一次清空接手,還沒做完")

    monkeypatch.setattr(hr, "schedule", fail)

    assert memory_handoff._handoff(["claim", "線B"]) == 1
    captured = capsys.readouterr()
    assert "已經排了一次" in captured.err
    assert "還沒認領" in captured.out
    assert handoff.load_all()[0].state == handoff.OPEN


def test_claim_outside_herdr_keeps_claiming_and_warns_to_clear(
    named, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config.commands import memory_handoff

    named("session-one", "acg")
    handoff.write("排程", "## Next\n- 下一步")
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)

    assert memory_handoff._handoff(["claim"]) == 0
    out = capsys.readouterr().out
    assert "已接手:排程" in out
    assert "/clear" in out
    assert handoff.load_all()[0].state == handoff.DONE


def test_claim_in_herdr_does_not_restart_a_finished_thread(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config import handoff_restart as hr
    from ai_config.commands import memory_handoff

    handoff.write("結案線", "內容")
    handoff.done("結案線")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.setattr(hr, "schedule", lambda thread="": pytest.fail("should not restart"))

    assert memory_handoff._handoff(["claim", "結案線"]) == 1
    assert "已結束" in capsys.readouterr().err


def test_codex_write_and_self_claim_schedules_restart(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config import handoff_restart as hr
    from ai_config.commands import memory_handoff

    thread_id = "019BB8DB-4D20-78EC-B186-898035EDD755"
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", thread_id)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p2")
    monkeypatch.setattr(hr, "_agent", lambda pane: {"agent": "codex"})
    scheduled: list[str] = []
    monkeypatch.setattr(hr, "schedule", lambda thread="": scheduled.append(thread) or "w1:p2")

    note = handoff.write("codex-線", "## Next\n- 補測試")
    assert note.author == thread_id.lower()

    assert memory_handoff._handoff(["claim", "codex-線"]) == 0
    out = capsys.readouterr().out
    assert scheduled == ["codex-線"]
    assert "這一輪結束後會自動清空再接手" in out
    assert handoff.load_all()[0].state == handoff.OPEN


def test_agy_write_and_self_claim_schedules_restart(
    notebook: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ai_config import handoff_restart as hr
    from ai_config import pane_agents
    from ai_config.commands import memory_handoff

    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")
    monkeypatch.setattr(pane_agents, "pane_pid", lambda pane, kind: None)
    monkeypatch.setattr(
        hr, "_agent", lambda pane: {"agent": "agy", "agent_session": {"value": "conv-agy-1"}},
    )
    scheduled: list[str] = []
    monkeypatch.setattr(hr, "schedule", lambda thread="": scheduled.append(thread) or "w1:p9")

    note = handoff.write("agy-線", "## Next\n- 補測試")
    assert note.author == "conv-agy-1"

    assert memory_handoff._handoff(["claim", "agy-線"]) == 0
    out = capsys.readouterr().out
    assert scheduled == ["agy-線"]
    assert "這一輪結束後會自動清空再接手" in out
    assert handoff.load_all()[0].state == handoff.OPEN


def test_others_left_by_this_session_ignores_empty_author(
    notebook: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)

    first = handoff.write("甲", "## Next\n- A")
    second = handoff.write("乙", "## Next\n- B")
    assert first.author == ""
    assert second.author == ""
    assert handoff.others_left_by_this_session(second) == []
    assert handoff.others_left_by_this_session(first) == []


def test_codex_claim_records_taker_and_protects_from_other_codex(
    notebook: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "019BB8DB-4D20-78EC-B186-000000000001")
    handoff.write("交接線", "進度一")

    monkeypatch.setenv("CODEX_THREAD_ID", "019BB8DB-4D20-78EC-B186-000000000002")
    claimed = handoff.claim("交接線")
    assert claimed.claimed_by == "019bb8db-4d20-78ec-b186-000000000002"

    # Original author cannot overwrite after taker claimed it
    monkeypatch.setenv("CODEX_THREAD_ID", "019BB8DB-4D20-78EC-B186-000000000001")
    with pytest.raises(ValueError, match="已經被"):
        handoff.write("交接線", "舊進度")

    # The taker itself CAN hand it back
    monkeypatch.setenv("CODEX_THREAD_ID", "019BB8DB-4D20-78EC-B186-000000000002")
    rehanded = handoff.write("交接線", "新進度")
    assert rehanded.state == handoff.OPEN
    assert rehanded.author == "019bb8db-4d20-78ec-b186-000000000002"


def test_a_conflict_copy_is_not_listed_as_a_thread(notebook: Path) -> None:
    """Sync saves an unmergeable handoff next to the remote's; it is not a second thread."""
    note = handoff.write("acg 收尾", "## Next\n- ship\n")
    copy = note.path.with_name(f"{note.path.stem}.conflict-gpu-20261211.md")
    copy.write_text(note.path.read_text(encoding="utf-8"), encoding="utf-8")

    assert [found.path for found in handoff.load_all()] == [note.path]


def _backdate_hours(path: Path, hours: float) -> None:
    """Move a note's updated stamp back by some hours, keeping its line endings."""
    from datetime import timedelta

    stamp = (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _rewrite(path, lambda text: re.sub(
        r"^updated: .*$", f"updated: {stamp}", text, count=1, flags=re.MULTILINE
    ))


def _memory_config(tmp_path: Path, **values: object) -> None:
    import json

    # config.json 的設定是扁平鍵:memory_handoff_done_grace_hours 之類
    flat = {f"memory_{key}": value for key, value in values.items()}
    (tmp_path / "config.json").write_text(json.dumps(flat), encoding="utf-8")


def test_a_finished_thread_is_archived_an_hour_later(notebook: Path) -> None:
    """A finished thread never lists again; waiting a month only cluttered handoff/.

    One shared notebook had 83 of its 84 handoffs finished and still in
    the working directory, all of them in every diff.
    """
    handoff.write("做完了", "內容")
    handoff.done("做完了")
    _backdate_hours(handoff.handoff_dir() / "做完了.md", 2)
    handoff.write("還在做的", "內容")

    assert handoff.archive_finished() == ["做完了"]
    assert (handoff.archive_dir() / "做完了.md").is_file()
    assert [n.thread for n in handoff.load_all()] == ["還在做的"]


def test_a_thread_finished_within_the_hour_stays(notebook: Path) -> None:
    handoff.write("剛結案", "內容")
    handoff.done("剛結案")
    _backdate_hours(handoff.handoff_dir() / "剛結案.md", 0.5)

    assert handoff.archive_finished() == []


def test_a_claimed_thread_follows_the_finished_rule(notebook: Path) -> None:
    """Picking a thread up closes it, so it is archived an hour after the pickup."""
    handoff.write("接走的", "內容")
    handoff.claim("接走的")
    _backdate_hours(handoff.handoff_dir() / "接走的.md", 2)

    assert handoff.archive_finished() == ["接走的"]


def test_an_open_thread_is_archived_only_after_the_idle_limit(notebook: Path) -> None:
    handoff.write("放了一週", "內容")
    _age_note(handoff.handoff_dir() / "放了一週.md", "updated", 7)
    handoff.write("放了一個多月", "內容")
    _age_note(handoff.handoff_dir() / "放了一個多月.md", "updated", 40)

    assert handoff.archive_finished() == ["放了一個多月"]
    assert [n.thread for n in handoff.load_all()] == ["放了一週"]


def test_archive_timing_comes_from_the_config(notebook: Path, tmp_path: Path) -> None:
    _memory_config(tmp_path, handoff_done_grace_hours=48, handoff_stale_archive_days=5)
    handoff.write("兩小時前結案", "內容")
    handoff.done("兩小時前結案")
    _backdate_hours(handoff.handoff_dir() / "兩小時前結案.md", 2)
    handoff.write("一週沒動", "內容")
    _age_note(handoff.handoff_dir() / "一週沒動.md", "updated", 7)

    assert handoff.archive_finished() == ["一週沒動"]


def test_a_zero_grace_archives_a_finished_thread_at_once(notebook: Path, tmp_path: Path) -> None:
    _memory_config(tmp_path, handoff_done_grace_hours=0)
    handoff.write("馬上收", "內容")
    handoff.done("馬上收")

    assert handoff.archive_finished() == ["馬上收"]


def test_a_zero_idle_limit_never_archives_an_open_thread(notebook: Path, tmp_path: Path) -> None:
    """0 means off; read literally it would sweep every waiting thread away."""
    _memory_config(tmp_path, handoff_stale_archive_days=0)
    handoff.write("很舊但沒人接", "內容")
    _age_note(handoff.handoff_dir() / "很舊但沒人接.md", "updated", 400)

    assert handoff.archive_finished() == []


@pytest.mark.parametrize("value", [True, -3, 0.5, "never", None])
def test_a_value_that_is_not_a_non_negative_integer_is_refused(
    notebook: Path, tmp_path: Path, value: object,
) -> None:
    """A typo names the file and stops; the default could delete what this machine keeps."""
    from ai_config import config

    if value is None:
        # null 等於沒設,用預設
        _memory_config(tmp_path, handoff_done_grace_hours=None)
        assert handoff.done_grace_hours() == handoff.DONE_GRACE_HOURS
        return
    _memory_config(tmp_path, handoff_done_grace_hours=value)

    with pytest.raises(config.ConfigError, match="memory_handoff_done_grace_hours must be a non-negative integer"):
        config.load_config()
    with pytest.raises(config.ConfigError):
        handoff.done_grace_hours()


def test_a_bad_value_still_lets_the_list_run(
    notebook: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Every session starts with the list; a config typo skips the tidying, not the list."""
    from ai_config.commands import memory as command

    handoff.write("等人接", "進度")
    _memory_config(tmp_path, handoff_stale_archive_days="30")

    assert command.run_memory(["handoff", "list"]) == 0

    out = capsys.readouterr().out
    assert "memory_handoff_stale_archive_days" in out
    assert "等人接" in out


def test_the_old_nested_memory_object_is_not_read(notebook: Path, tmp_path: Path) -> None:
    """Only the flat keys count; the nested form was never released."""
    import json

    (tmp_path / "config.json").write_text(
        json.dumps({"memory": {"handoff_done_grace_hours": 48}}), encoding="utf-8",
    )

    assert handoff.done_grace_hours() == handoff.DONE_GRACE_HOURS


def test_claiming_an_archived_thread_says_who_took_it(notebook: Path) -> None:
    """A second session asking an hour later should hear who took it, not that it never existed."""
    handoff.write("被接走的", "內容")
    handoff.claim("被接走的")
    _backdate_hours(handoff.handoff_dir() / "被接走的.md", 2)
    handoff.archive_finished()

    with pytest.raises(ValueError, match="接走並歸檔"):
        handoff.claim("被接走的")


def test_claiming_an_archived_finished_thread_says_it_ended(notebook: Path) -> None:
    handoff.write("結案的", "內容")
    handoff.done("結案的")
    _backdate_hours(handoff.handoff_dir() / "結案的.md", 2)
    handoff.archive_finished()

    with pytest.raises(ValueError, match="已結束並歸檔"):
        handoff.claim("結案的")


def test_a_thread_never_written_is_still_missing(notebook: Path) -> None:
    with pytest.raises(ValueError, match="沒有這則交接"):
        handoff.claim("從來沒有")


def test_the_first_big_archive_names_only_a_few_threads(
    notebook: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first list after upgrading moves dozens of threads at once."""
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    for number in range(12):
        name = f"舊線{number:02d}"
        handoff.write(name, "內容")
        handoff.done(name)
        _backdate_hours(handoff.handoff_dir() / f"{name}.md", 2)

    assert command.run_memory(["handoff", "list"]) == 0

    line = next(text for text in capsys.readouterr().out.splitlines() if "已把" in text)
    assert "已把 12 條結案" in line
    assert line.endswith("等 12 條")
    assert line.count("舊線") == 10
    assert len(list(handoff.archive_dir().glob("*.md"))) == 12


def test_the_writer_cannot_reopen_a_thread_taken_and_archived(
    notebook: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Archiving an hour after pickup must not drop the overwrite guard.

    The guard exists because a writer's session wrote the same thread again
    after another session took it, turning it back into one to pick up.
    """
    handoff.write("交接中", "進度")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("交接中")
    _backdate_hours(handoff.handoff_dir() / "交接中.md", 2)
    handoff.archive_finished()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")

    with pytest.raises(ValueError, match="已經被 session 接走了"):
        handoff.write("交接中", "又寫一次")

    assert handoff.write("交接中", "確定要覆寫", force=True).state == handoff.OPEN


def test_the_taker_may_write_its_archived_thread_again(
    notebook: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    handoff.write("交接中", "進度")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("交接中")
    _backdate_hours(handoff.handoff_dir() / "交接中.md", 2)
    handoff.archive_finished()

    assert handoff.write("交接中", "接著寫").state == handoff.OPEN


def test_a_name_reused_after_a_done_or_an_old_claim_opens_a_new_thread(
    notebook: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    handoff.write("收尾", "第一次")
    handoff.done("收尾")
    _backdate_hours(handoff.handoff_dir() / "收尾.md", 2)
    handoff.archive_finished()
    assert handoff.write("收尾", "第二次").state == handoff.OPEN

    handoff.write("release", "第一次")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("release")
    _age_note(handoff.handoff_dir() / "release.md", "updated", 40)
    handoff.archive_finished()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")
    assert handoff.write("release", "第二次").state == handoff.OPEN


def test_an_archived_record_of_another_thread_is_not_mistaken_for_this_one(
    notebook: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """api.v2 archived as api.v2.md must not guard a thread named api."""
    handoff.write("api.v2", "進度")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("api.v2")
    _backdate_hours(handoff.handoff_dir() / "api.v2.md", 2)
    handoff.archive_finished()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")

    assert handoff.write("api", "另一條線").state == handoff.OPEN


def test_the_idle_limit_counts_hours_not_calendar_days(notebook: Path, tmp_path: Path) -> None:
    """One day is 24 hours since the last update, not 'yesterday or before'."""
    _memory_config(tmp_path, handoff_stale_archive_days=1)
    handoff.write("二十五小時", "內容")
    _backdate_hours(handoff.handoff_dir() / "二十五小時.md", 25)
    handoff.write("二十三小時", "內容")
    _backdate_hours(handoff.handoff_dir() / "二十三小時.md", 23)

    assert handoff.archive_finished() == ["二十五小時"]


def test_turning_off_idle_archiving_keeps_the_overwrite_guard(
    notebook: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _memory_config(tmp_path, handoff_stale_archive_days=0)
    handoff.write("交接中", "進度")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    handoff.claim("交接中")
    _backdate_hours(handoff.handoff_dir() / "交接中.md", 2)
    handoff.archive_finished()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")

    with pytest.raises(ValueError, match="已經被 session 接走了"):
        handoff.write("交接中", "又寫一次")


def test_an_archived_thread_in_the_old_claimed_state_still_reads_as_taken(notebook: Path) -> None:
    archive = handoff.archive_dir()
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "舊版持有.md").write_bytes(
        "---\nthread: 舊版持有\nproject: o--r\nstate: claimed\nauthor: a\n"
        "updated: 2026-01-01T00:00:00Z\n---\n\n內容\n".encode()
    )

    with pytest.raises(ValueError, match="歸檔"):
        handoff.claim("舊版持有")


def test_an_endless_config_value_is_refused(notebook: Path, tmp_path: Path) -> None:
    """json reads Infinity and NaN; neither is a number of days."""
    from ai_config import config

    (tmp_path / "config.json").write_text(
        '{"memory_handoff_archive_keep_days": Infinity}', encoding="utf-8",
    )

    with pytest.raises(config.ConfigError):
        handoff.archive_keep_days()

def test_one_thread_that_cannot_move_does_not_stop_the_rest(
    notebook: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("第一條", "卡住的", "第三條"):
        handoff.write(name, "內容")
        handoff.done(name)
        _backdate_hours(handoff.handoff_dir() / f"{name}.md", 2)
    real = handoff.os.replace

    def replace(source: object, target: object) -> None:
        if "卡住的" in str(source):
            raise PermissionError("檔案被鎖住")
        real(source, target)

    monkeypatch.setattr(handoff.os, "replace", replace)
    failed: list[tuple[str, str]] = []

    assert sorted(handoff.archive_finished(failed=failed)) == ["第一條", "第三條"]
    assert [thread for thread, _ in failed] == ["卡住的"]
    assert "檔案被鎖住" in failed[0][1]
    assert (handoff.handoff_dir() / "卡住的.md").is_file()


def test_a_linked_archive_directory_leaves_the_list_working(
    notebook: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every session starts with handoff list; a swapped archive/ must not break it."""
    from ai_config.commands import memory as command

    monkeypatch.setattr(
        memory_paths, "project_key", lambda cwd=None: memory_paths.ProjectKey("o--r", True, "t"),
    )
    handoff.write("結案的", "內容")
    handoff.done("結案的")
    _backdate_hours(handoff.handoff_dir() / "結案的.md", 2)
    handoff.write("待接手", "內容")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        handoff.archive_dir().symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("this platform cannot create a symlink here")

    assert command.run_memory(["handoff", "list"]) == 0

    out = capsys.readouterr()
    text = out.out + out.err
    assert "待接手" in text
    assert "沒搬成" in text and "結案的" in text
    assert list(elsewhere.iterdir()) == []
    assert (handoff.handoff_dir() / "結案的.md").is_file()
