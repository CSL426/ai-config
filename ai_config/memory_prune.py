"""Delete what shared memory no longer needs, only after it has been looked at.

For now this covers handoff/archive/: finished threads are archived an hour
after they close (see handoff.archive_finished) and kept there for
``handoff_archive_keep_days``. Nothing here runs by itself; `acg memory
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
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import handoff
from .memory_paths import assert_plain_path, is_conflict_copy
from .safety import is_reparse_point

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
    if not expired:
        return plan
    backed_up, plan.git_problem = committed_unchanged(directory)
    hidden, _ = hidden_from_git(directory)
    for path in expired:
        # 被設成不看改動的檔,Git 說沒改不代表真的沒改;--include-untracked 也不刪
        if path.name in hidden:
            plan.hidden_from_git.append(path)
        elif path.name in backed_up or include_untracked:
            plan.delete.append(path)
        else:
            plan.not_in_git.append(path)
    return plan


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
    result = PruneResult()
    again = plan_archive(plan.keep_days, include_untracked=plan.include_untracked, now=plan.now)
    still = set(again.delete)
    for path in plan.delete:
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
