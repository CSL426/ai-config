"""acg memory prune: list what shared memory can let go of; delete it only with --yes."""

from pathlib import Path

from ..config import ConfigError
from ..console import HELP_FLAGS, log_error, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

USAGE = f"Usage: {ENTRYPOINT} memory prune [--yes] [--include-untracked]"
# 一次列太多會把結論擠出畫面;數字照實說
_SHOWN = 20
_ARCHIVE_KEY = "memory_handoff_archive_keep_days"


def _kb(size: int) -> str:
    return f"{size / 1024:.1f} KB"


def _list(paths: list[Path], dates: "dict[Path, str]") -> None:
    for path in paths[:_SHOWN]:
        when = dates.get(path)
        print(f"    {path.name}" + (f"  ({when})" if when else ""))
    if len(paths) > _SHOWN:
        print(f"    …還有 {len(paths) - _SHOWN} 個")


def run_prune(args: list[str]) -> int:
    from .. import handoff
    from .. import memory_prune as prune

    if any(flag in HELP_FLAGS for flag in args):
        log_info(USAGE)
        return 0
    unknown = [flag for flag in args if flag not in {"--yes", "--include-untracked"}]
    if unknown:
        log_error(USAGE)
        return 1
    apply = "--yes" in args
    include_untracked = "--include-untracked" in args

    try:
        plan = prune.plan_archive(include_untracked=include_untracked)
    except ConfigError as exc:
        # 保留天數讀錯就不猜:退回預設可能刪掉這台本來要留的東西
        log_error(str(exc))
        return 1
    where = f"handoff/{handoff.ARCHIVE_DIR_NAME}/"
    if plan.keep_days <= 0:
        log_info(f"{where}:這台機器的 {_ARCHIVE_KEY} 是 0,封存的交接不清")
        return 0
    days = int(plan.keep_days) if float(plan.keep_days).is_integer() else plan.keep_days
    # 天數是各機器自己的設定,這台刪了推上去就等於幫每台都刪了,所以每次都講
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

    if not apply:
        if plan.delete:
            log_info("這是預覽,沒有刪任何檔;加 --yes 才刪")
        return 0
    if not plan.delete:
        return 0
    result = prune.apply_archive(plan)
    for path, reason in result.failed:
        log_warn(f"沒刪 {path.name}:{reason}")
    if result.removed:
        # 不自動提交:刪除和其他記憶變更一樣,由人看過差異再推
        log_success(
            f"已刪 {len(result.removed)} 個、{_kb(result.freed)};"
            f"用 {ENTRYPOINT} memory push 審過再提交"
        )
    return 1 if result.failed else 0
