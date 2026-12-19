"""Delete what shared memory no longer needs, only after it has been looked at.

Two things grow without bound: remember's finished journals
(``projects/<key>/journal/today-<date>.done.md``) and handoff/archive/.
Journals are kept ``memory_journal_keep_days`` by the date in their name,
and each project keeps its newest ``memory_journal_keep_min`` whatever their
age; finished threads are archived an hour after they close (see
handoff.archive_finished) and kept there for
``memory_handoff_archive_keep_days``. Nothing here runs by itself; `acg memory
prune` lists what would go and deletes only with --yes, and never commits.

Git history is the backup for a deleted note, but only for a note Git has.
A memory directory can hold far more files than Git tracks (one machine had
about five thousand files with a thousand tracked), so a file counts as
backed up only when HEAD has it at that path and the working tree has not
changed it. Anything else is reported and kept unless the caller says
otherwise. When Git cannot be asked, nothing counts as backed up.
"""

import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from . import handoff, memory_paths
from .memory_paths import JOURNAL_DIR_NAME, PROJECTS_NAME, assert_plain_path, is_conflict_copy
from .safety import is_reparse_point

# remember 把滾進 recent/archive 的當天日誌改名成這樣;別的檔名一律不碰,
# 外掛哪天改了格式,這裡就什麼都不刪,而不是刪錯
_DONE_JOURNAL = re.compile(r"^today-(\d{4}-\d{2}-\d{2})\.done\.md$")
# 日誌保留天數、每個專案至少留幾個、status 提示門檻;config.json 的
# memory_journal_keep_days / memory_journal_keep_min / memory_journal_prune_hint 可以改
JOURNAL_KEEP_DAYS = 45
JOURNAL_KEEP_MIN = 10
JOURNAL_PRUNE_HINT = 100
# 撞名歸檔時加的後綴:<線>.<日期>.md 或 <線>.<日期>-<N>.md
_STAMP_SUFFIX = re.compile(r"\.(\d{4}-\d{2}-\d{2})(?:-\d+)?$")
# 能刪的只有已經結束的線;舊版的「持有中」也算(持有者多半早就不在了)
_FINISHED = (handoff.DONE, "claimed")
# 這些變數會讓 git 去問別的 repository:那邊剛好有同名檔,沒提交的筆記就會被當成有備份
_REPO_OVERRIDES = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
)


@dataclass
class ArchivePlan:
    """What prune would do in handoff/archive/, and why each kept file stays."""

    keep_days: float
    directory: Path
    include_untracked: bool = False
    now: "datetime | None" = None
    delete: list[Path] = field(default_factory=list)
    # 過期、已結束,但 Git 沒有這一版:刪了就找不回來
    not_in_git: list[Path] = field(default_factory=list)
    hidden_from_git: list[Path] = field(default_factory=list)
    still_open: list[Path] = field(default_factory=list)
    undated: list[Path] = field(default_factory=list)
    refused: list[tuple[Path, str]] = field(default_factory=list)
    # 問不到 Git 時的原因;空字串表示問到了
    git_problem: str = ""
    dates: dict[Path, str] = field(default_factory=dict)

    def size(self, paths: "list[Path] | None" = None) -> int:
        total = 0
        for path in self.delete if paths is None else paths:
            try:
                total += path.stat().st_size
            except OSError:
                continue
        return total


def _git(directory: Path, *args: str) -> "subprocess.CompletedProcess[bytes] | None":
    try:
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(directory), *args],
            capture_output=True, check=False, timeout=60,
            # 檔名是人取的:當成字面路徑;也不要為了 status 去搶 index.lock
            env={
                **{key: value for key, value in os.environ.items() if key not in _REPO_OVERRIDES},
                "GIT_LITERAL_PATHSPECS": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0",
            },
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _names(raw: bytes) -> set[str]:
    return {
        entry.decode("utf-8", "surrogateescape")
        for entry in raw.split(b"\0") if entry
    }


def hidden_from_git(directory: Path) -> "tuple[set[str], str]":
    """File names directly in ``directory`` whose changes Git has been told not to look at.

    skip-worktree and assume-unchanged make ``git diff`` report a file as
    unchanged whatever is on disk, so neither can vouch for a backup. The
    second value says why Git could not be asked.
    """
    listed = _git(directory, "ls-files", "-v", "-z", "--", ".")
    if listed is None:
        return set(), "找不到 git"
    if listed.returncode != 0:
        return set(), "讀不到 git ls-files"
    hidden = set()
    for entry in listed.stdout.split(b"\0"):
        if len(entry) < 3:
            continue
        tag, name = entry[:1], entry[2:]
        # 小寫標記是 assume-unchanged,S 是 skip-worktree
        if tag.islower() or tag == b"S":
            hidden.add(name.decode("utf-8", "surrogateescape"))
    return hidden, ""


def committed_unchanged(directory: Path) -> "tuple[set[str], str]":
    """File names directly in ``directory`` that HEAD has and the working tree has not changed.

    The second value says why Git could not be asked; then the set is empty,
    so nothing is treated as backed up. A file Git is told not to check is
    never counted as unchanged.
    """
    listed = _git(directory, "ls-tree", "-z", "--name-only", "HEAD", "--", ".")
    if listed is None:
        return set(), "找不到 git"
    if listed.returncode != 0:
        reason = listed.stderr.decode("utf-8", "replace").strip().splitlines()
        return set(), reason[0] if reason else "這裡不是 Git 工作區"
    # 比到 HEAD:暫存了但還沒提交的改動,歷史裡一樣沒有
    changed = _git(directory, "diff", "--name-only", "-z", "--relative", "HEAD", "--", ".")
    if changed is None or changed.returncode != 0:
        return set(), "讀不到 git diff"
    hidden, problem = hidden_from_git(directory)
    if problem:
        return set(), problem
    return _names(listed.stdout) - _names(changed.stdout) - hidden, ""


def _when(path: Path, fields: dict[str, str]) -> "datetime | None":
    """When the archived thread was last touched: its updated field, else the name's date."""
    try:
        return datetime.strptime(fields.get("updated", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        pass
    # 線名本身就以日期結尾(「週報.2026-01-05」)時,那個日期不是歸檔撞名加的
    thread = fields.get("thread", "")
    if thread and handoff._slug(thread) == path.stem:
        return None
    stamp = _STAMP_SUFFIX.search(path.stem)
    if not stamp:
        return None
    try:
        return datetime.strptime(stamp.group(1), "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None


def plan_archive(
    keep_days: "float | None" = None,
    *,
    include_untracked: bool = False,
    now: "datetime | None" = None,
) -> ArchivePlan:
    """Sort handoff/archive/ into what prune deletes and what it keeps, changing nothing."""
    days = handoff.archive_keep_days() if keep_days is None else keep_days
    directory = handoff.archive_dir()
    plan = ArchivePlan(
        keep_days=days, directory=directory, include_untracked=include_untracked, now=now,
    )
    # 0 表示永不刪;目錄不在就沒什麼好做
    if days <= 0 or not directory.exists():
        return plan
    try:
        assert_plain_path(directory, directory=True)
    except RuntimeError as exc:
        plan.refused.append((directory, str(exc)))
        return plan
    try:
        cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    except OverflowError:
        # 天數大到算不出日期:沒有任何檔有那麼舊
        return plan
    expired: list[Path] = []
    for path in sorted(directory.glob("*.md")):
        if is_reparse_point(path):
            plan.refused.append((path, "是連結或 reparse point"))
            continue
        if not path.is_file() or is_conflict_copy(path.name):
            continue
        try:
            fields = handoff.raw_fields(path)
        except (UnicodeDecodeError, OSError):
            fields = None
        when = _when(path, fields or {})
        if when is None:
            plan.undated.append(path)
            continue
        if when >= cutoff:
            continue
        plan.dates[path] = when.strftime("%Y-%m-%d")
        state = (fields or {}).get("state", "")
        if state not in _FINISHED:
            plan.still_open.append(path)
            continue
        expired.append(path)
    if expired:
        plan.git_problem = _sort_by_backup(
            directory, expired, include_untracked,
            plan.delete, plan.not_in_git, plan.hidden_from_git,
        )
    return plan


def _sort_by_backup(
    directory: Path,
    expired: list[Path],
    include_untracked: bool,
    delete: list[Path],
    not_in_git: list[Path],
    hidden_from_git_paths: list[Path],
) -> str:
    """Split expired files by whether Git can give them back; return why Git could not be asked."""
    backed_up, problem = committed_unchanged(directory)
    hidden, _ = hidden_from_git(directory)
    for path in expired:
        # 被設成不看改動的檔,Git 說沒改不代表真的沒改;--include-untracked 也不刪
        if path.name in hidden:
            hidden_from_git_paths.append(path)
        elif path.name in backed_up or include_untracked:
            delete.append(path)
        else:
            not_in_git.append(path)
    return problem


@dataclass
class PruneResult:
    removed: list[Path] = field(default_factory=list)
    freed: int = 0
    failed: list[tuple[Path, str]] = field(default_factory=list)


def apply_archive(plan: ArchivePlan) -> PruneResult:
    """Delete the plan's files that still qualify now; say what was kept and why.

    The archive is judged again first: a file rewritten since the preview,
    or no longer the version Git has, is kept rather than deleted on the
    strength of an older look.
    """
    again = plan_archive(plan.keep_days, include_untracked=plan.include_untracked, now=plan.now)
    return _unlink(plan.delete, set(again.delete))


def _unlink(planned: list[Path], still: set[Path]) -> PruneResult:
    """Delete what was previewed and still qualifies on a fresh look."""
    result = PruneResult()
    for path in planned:
        if path not in still:
            result.failed.append((path, "預覽之後有改動,這次不刪"))
            continue
        try:
            # 列清單到刪除之間,目錄可能被換成連結
            assert_plain_path(path, directory=False)
            if not path.is_file():
                result.failed.append((path, "已經不在了"))
                continue
            size = path.stat().st_size
            path.unlink()
        except (OSError, RuntimeError) as exc:
            result.failed.append((path, str(exc)))
            continue
        result.removed.append(path)
        result.freed += size
    return result


def journal_keep_days() -> int:
    """Days a finished journal is kept on this machine; 0 keeps them all."""
    from .config import memory_setting

    return memory_setting("memory_journal_keep_days", JOURNAL_KEEP_DAYS)


def journal_keep_min() -> int:
    """How many of its newest finished journals each project keeps whatever their age."""
    from .config import memory_setting

    return memory_setting("memory_journal_keep_min", JOURNAL_KEEP_MIN)


def journal_prune_hint() -> int:
    """How many prunable journals across projects make status suggest a prune."""
    from .config import memory_setting

    return memory_setting("memory_journal_prune_hint", JOURNAL_PRUNE_HINT)


def _journal_day(name: str) -> "date | None":
    found = _DONE_JOURNAL.match(name)
    if not found:
        return None
    try:
        return date.fromisoformat(found.group(1))
    except ValueError:
        return None


@dataclass
class JournalProject:
    """One project's journal directory: what goes, and what stays and why."""

    key: str
    directory: Path
    delete: list[Path] = field(default_factory=list)
    not_in_git: list[Path] = field(default_factory=list)
    hidden_from_git: list[Path] = field(default_factory=list)
    # 已過期,但這個專案最新的 keep_min 個之一
    kept_for_min: list[Path] = field(default_factory=list)
    refused: list[tuple[Path, str]] = field(default_factory=list)
    git_problem: str = ""
    dates: dict[Path, str] = field(default_factory=dict)

    @property
    def expired(self) -> list[Path]:
        return [*self.delete, *self.not_in_git, *self.hidden_from_git]


@dataclass
class JournalPlan:
    """What prune would do in every project's journal/ directory."""

    keep_days: int
    keep_min: int
    include_untracked: bool = False
    today: "date | None" = None
    project: "str | None" = None
    projects: list[JournalProject] = field(default_factory=list)
    refused: list[tuple[Path, str]] = field(default_factory=list)
    found_project: bool = False

    @property
    def delete(self) -> list[Path]:
        return [path for entry in self.projects for path in entry.delete]

    @property
    def dates(self) -> dict[Path, str]:
        return {path: day for entry in self.projects for path, day in entry.dates.items()}

    def size(self, paths: "list[Path] | None" = None) -> int:
        total = 0
        for path in self.delete if paths is None else paths:
            try:
                total += path.stat().st_size
            except OSError:
                continue
        return total


def _sort_journals(entry: JournalProject, keep_days: int, keep_min: int, today: date) -> list[Path]:
    """The project's finished journals past the keep period, minus its newest ``keep_min``."""
    try:
        cutoff = today - timedelta(days=keep_days)
    except OverflowError:
        # 天數大到算不出日期:沒有任何檔有那麼舊
        return []
    dated: list[tuple[date, str, Path]] = []
    for path in entry.directory.iterdir():
        day = _journal_day(path.name)
        if day is None:
            # today-*.md(還沒 done)、recent.md、archive.md、.gitignore、
            # *.from-journal、衝突副本都不符合檔名,永遠不刪
            continue
        if is_reparse_point(path):
            entry.refused.append((path, "是連結或 reparse point"))
            continue
        if not path.is_file():
            continue
        dated.append((day, path.name, path))
    # 年齡看檔名日期,不看 mtime:clone 下來的 mtime 全是同一天
    dated.sort(reverse=True)
    expired = []
    for position, (day, _, path) in enumerate(dated):
        if day >= cutoff:
            continue
        entry.dates[path] = day.isoformat()
        if position < keep_min:
            entry.kept_for_min.append(path)
            continue
        expired.append(path)
    return sorted(expired)


def _journal_dirs(plan: JournalPlan) -> "list[tuple[str, Path]]":
    """Each project's journal/ under projects/, refusing any that is or sits under a link."""
    root = memory_paths.memory_dir() / PROJECTS_NAME
    if not root.is_dir():
        return []
    try:
        assert_plain_path(root, directory=True)
    except RuntimeError as exc:
        plan.refused.append((root, str(exc)))
        return []
    found = []
    for project in sorted(root.iterdir()):
        if plan.project is not None and project.name != plan.project:
            continue
        if is_reparse_point(project):
            plan.found_project = True
            plan.refused.append((project, "是連結或 reparse point"))
            continue
        if not project.is_dir():
            continue
        plan.found_project = True
        journal = project / JOURNAL_DIR_NAME
        if not os.path.lexists(journal):
            continue
        if is_reparse_point(journal):
            plan.refused.append((journal, "是連結或 reparse point"))
            continue
        if not journal.is_dir():
            continue
        found.append((project.name, journal))
    return found


def plan_journals(
    keep_days: "int | None" = None,
    keep_min: "int | None" = None,
    *,
    project: "str | None" = None,
    include_untracked: bool = False,
    today: "date | None" = None,
    ask_git: bool = True,
) -> JournalPlan:
    """Sort every project's finished journals into what prune deletes and what it keeps, changing nothing.

    Only ``projects/<key>/journal/`` is looked at; the machine's own
    ``memory/journal/`` links are never reached. ``ask_git=False`` skips the
    backup check and puts every expired journal under ``delete``, for a
    quick count.
    """
    plan = JournalPlan(
        keep_days=journal_keep_days() if keep_days is None else keep_days,
        keep_min=journal_keep_min() if keep_min is None else keep_min,
        include_untracked=include_untracked, today=today, project=project,
    )
    # 0 表示不清
    if plan.keep_days <= 0:
        return plan
    day = today or date.today()
    for key, directory in _journal_dirs(plan):
        entry = JournalProject(key=key, directory=directory)
        plan.projects.append(entry)
        expired = _sort_journals(entry, plan.keep_days, plan.keep_min, day)
        if not expired:
            continue
        if not ask_git:
            entry.delete.extend(expired)
            continue
        entry.git_problem = _sort_by_backup(
            directory, expired, include_untracked,
            entry.delete, entry.not_in_git, entry.hidden_from_git,
        )
    return plan


def apply_journals(plan: JournalPlan) -> PruneResult:
    """Delete the plan's journals that still qualify now; a changed one is kept."""
    again = plan_journals(
        plan.keep_days, plan.keep_min, project=plan.project,
        include_untracked=plan.include_untracked, today=plan.today,
    )
    return _unlink(plan.delete, set(again.delete))
