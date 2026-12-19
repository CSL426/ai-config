"""acg memory prune: list what shared memory can let go of; delete it only with --yes."""

from pathlib import Path
from typing import TYPE_CHECKING

from ..config import ConfigError
from ..console import HELP_FLAGS, log_error, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

if TYPE_CHECKING:
    from ..memory_prune import ArchivePlan, JournalPlan

USAGE = (
    f"Usage: {ENTRYPOINT} memory prune [--yes] [--include-untracked] "
    "[--project <key>|--all]"
)
# 一次列太多會把結論擠出畫面;數字照實說
_SHOWN = 20
_ARCHIVE_KEY = "memory_handoff_archive_keep_days"
_JOURNAL_DAYS_KEY = "memory_journal_keep_days"
_JOURNAL_MIN_KEY = "memory_journal_keep_min"


def _kb(size: int) -> str:
    return f"{size / 1024:.1f} KB"


def _list(paths: list[Path], dates: "dict[Path, str]") -> None:
    for path in paths[:_SHOWN]:
        when = dates.get(path)
        print(f"    {path.name}" + (f"  ({when})" if when else ""))
    if len(paths) > _SHOWN:
        print(f"    …還有 {len(paths) - _SHOWN} 個")


def _parse(args: list[str]) -> "tuple[set[str], str | None] | None":
    """The flags given and the project named by --project; None when the line is wrong."""
    flags: set[str] = set()
    project = None
    rest = list(args)
    while rest:
        flag = rest.pop(0)
        if flag == "--project":
            if not rest or rest[0].startswith("-") or project is not None:
                return None
            project = rest.pop(0)
        elif flag in {"--yes", "--include-untracked", "--all"}:
            flags.add(flag)
        else:
            return None
    if project is not None and "--all" in flags:
        return None
    return flags, project


def _show_journals(plan: "JournalPlan", apply: bool) -> None:
    where = "projects/*/journal/" if plan.project is None else f"projects/{plan.project}/journal/"
    if plan.keep_days <= 0:
        log_info(f"{where}:這台機器的 {_JOURNAL_DAYS_KEY} 是 0,日誌不清")
        return
    # 天數是各機器自己的設定,這台刪了推上去就等於幫每台都刪了,所以每次都講
    log_info(
        f"{where}:這台機器保留 {plan.keep_days} 天({_JOURNAL_DAYS_KEY}),"
        f"每個專案至少留最新 {plan.keep_min} 個({_JOURNAL_MIN_KEY}),"
        "只清 today-<日期>.done.md"
    )
    for path, reason in plan.refused:
        log_warn(f"跳過 {path}:{reason}")
    for entry in plan.projects:
        for path, reason in entry.refused:
            log_warn(f"跳過 {path}:{reason}")

    doomed = [entry for entry in plan.projects if entry.delete]
    if doomed:
        verb = "會刪" if not apply else "要刪"
        log_info(f"{verb} {len(plan.delete)} 個日誌({_kb(plan.size())}),分在 {len(doomed)} 個專案:")
        for entry in doomed[:_SHOWN]:
            days = sorted(entry.dates[path] for path in entry.delete)
            print(
                f"    {entry.key}  {len(entry.delete)} 個、{_kb(plan.size(entry.delete))}"
                f"  ({days[0]} ~ {days[-1]})"
            )
        if len(doomed) > _SHOWN:
            print(f"    …還有 {len(doomed) - _SHOWN} 個專案")
    else:
        # 外掛改了檔名格式時也會落在這裡:0 檔可清是安全的失敗,要看得出來
        log_info("沒有可以刪的日誌(0 檔可清)")

    not_in_git = [entry for entry in plan.projects if entry.not_in_git]
    if not_in_git:
        count = sum(len(entry.not_in_git) for entry in not_in_git)
        problems = sorted({entry.git_problem for entry in not_in_git if entry.git_problem})
        why = f"問不到 Git({'、'.join(problems)})" if problems else "Git 裡沒有這一版"
        log_warn(
            f"{count} 個日誌已過期,但{why},刪了就找不回來,所以不刪"
            f"(先 {ENTRYPOINT} memory push,或確定不要了再加 --include-untracked):"
        )
        for entry in not_in_git[:_SHOWN]:
            print(f"    {entry.key}  {len(entry.not_in_git)} 個")
        if len(not_in_git) > _SHOWN:
            print(f"    …還有 {len(not_in_git) - _SHOWN} 個專案")
    hidden = sum(len(entry.hidden_from_git) for entry in plan.projects)
    if hidden:
        log_warn(
            f"{hidden} 個日誌已過期,但 Git 被設成不看它的改動"
            "(skip-worktree 或 assume-unchanged),看不出有沒有備份,所以不刪"
        )
    kept = sum(len(entry.kept_for_min) for entry in plan.projects)
    if kept:
        log_info(f"{kept} 個日誌已過期,但還在所屬專案最新的 {plan.keep_min} 個裡,留著")


def _show_archive(plan: "ArchivePlan", apply: bool) -> None:
    from .. import handoff

    where = f"handoff/{handoff.ARCHIVE_DIR_NAME}/"
    if plan.keep_days <= 0:
        log_info(f"{where}:這台機器的 {_ARCHIVE_KEY} 是 0,封存的交接不清")
        return
    days = int(plan.keep_days) if float(plan.keep_days).is_integer() else plan.keep_days
    log_info(f"{where}:這台機器保留 {days} 天({_ARCHIVE_KEY}),只清已結束的線")

    for path, reason in plan.refused:
        log_warn(f"跳過 {path}:{reason}")
    if plan.delete:
        verb = "會刪" if not apply else "要刪"
        log_info(f"{verb} {len(plan.delete)} 個({_kb(plan.size())}):")
        _list(plan.delete, plan.dates)
    else:
        log_info("沒有可以刪的封存交接")
    if plan.not_in_git:
        why = f"問不到 Git({plan.git_problem})" if plan.git_problem else "Git 裡沒有這一版"
        log_warn(
            f"{len(plan.not_in_git)} 個已過期,但{why},刪了就找不回來,所以不刪"
            f"(先 {ENTRYPOINT} memory push,或確定不要了再加 --include-untracked):"
        )
        _list(plan.not_in_git, plan.dates)
    if plan.hidden_from_git:
        log_warn(
            f"{len(plan.hidden_from_git)} 個已過期,但 Git 被設成不看它的改動"
            "(skip-worktree 或 assume-unchanged),看不出有沒有備份,所以不刪:"
        )
        _list(plan.hidden_from_git, plan.dates)
    if plan.still_open:
        log_info(f"{len(plan.still_open)} 個已過期但還是待接手的狀態,不刪,只列出來:")
        _list(plan.still_open, plan.dates)
    if plan.undated:
        log_info(f"{len(plan.undated)} 個讀不到日期,不刪:")
        _list(plan.undated, {})


def run_prune(args: list[str]) -> int:
    from .. import memory_prune as prune

    if any(flag in HELP_FLAGS for flag in args):
        log_info(USAGE)
        return 0
    parsed = _parse(args)
    if parsed is None:
        log_error(USAGE)
        return 1
    flags, project = parsed
    apply = "--yes" in flags
    include_untracked = "--include-untracked" in flags

    try:
        journals = prune.plan_journals(project=project, include_untracked=include_untracked)
        # 封存的交接不分專案,只在整體清理時處理
        archive = None if project else prune.plan_archive(include_untracked=include_untracked)
    except ConfigError as exc:
        # 保留天數讀錯就不猜:退回預設可能刪掉這台本來要留的東西
        log_error(str(exc))
        return 1
    if project is not None and journals.keep_days > 0 and not journals.found_project:
        log_error(f"projects/ 底下沒有 {project} 這個專案鍵")
        return 1

    _show_journals(journals, apply)
    if archive is not None:
        _show_archive(archive, apply)
    else:
        log_info("指定 --project 時只看那個專案的日誌,handoff/archive/ 不在這次範圍")

    doomed = len(journals.delete) + (len(archive.delete) if archive is not None else 0)
    if not apply:
        if doomed:
            log_info("這是預覽,沒有刪任何檔;加 --yes 才刪")
        return 0
    if not doomed:
        return 0
    results = [prune.apply_journals(journals)] if journals.delete else []
    if archive is not None and archive.delete:
        results.append(prune.apply_archive(archive))
    removed = sum(len(result.removed) for result in results)
    freed = sum(result.freed for result in results)
    failed = [item for result in results for item in result.failed]
    for path, reason in failed:
        log_warn(f"沒刪 {path.name}:{reason}")
    if removed:
        # 不自動提交:刪除和其他記憶變更一樣,由人看過差異再推
        log_success(f"已刪 {removed} 檔、{_kb(freed)};用 {ENTRYPOINT} memory push 審過再提交")
    return 1 if failed else 0
