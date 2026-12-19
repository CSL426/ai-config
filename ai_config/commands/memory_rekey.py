"""acg memory rekey: fold one project key's notebook folder into another."""

from ..console import HELP_FLAGS, log_error, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

USAGE = f"Usage: {ENTRYPOINT} memory rekey <old-key> <new-key> [--yes] [--create]"
# 一次列太多會把結論擠出畫面;數字照實說
_SHOWN = 20


def _parse(args: list[str]) -> "tuple[str, str, set[str]] | None":
    keys = [arg for arg in args if not arg.startswith("-")]
    flags = {arg for arg in args if arg.startswith("-")}
    if len(keys) != 2 or not flags <= {"--yes", "--create"}:
        return None
    return keys[0], keys[1], flags


def _show(title: str, lines: list[str]) -> None:
    if not lines:
        return
    log_info(title)
    for line in lines[:_SHOWN]:
        print(f"    {line}")
    if len(lines) > _SHOWN:
        print(f"    …還有 {len(lines) - _SHOWN} 項")


def run_rekey(args: list[str]) -> int:
    if any(arg in HELP_FLAGS for arg in args):
        log_info(USAGE)
        log_info(
            "把 projects/<舊鍵>/ 併進 projects/<新鍵>/:日誌撞名時兩份都留,"
            "其他同名檔留在舊鍵等人合併;預設只列出,加 --yes 才搬,不會自動提交"
        )
        return 0
    parsed = _parse(args)
    if parsed is None:
        log_error(USAGE)
        return 1
    old_key, new_key, flags = parsed
    from .. import memory_journal

    plan = memory_journal.plan_key_merge(old_key, new_key)
    if not plan.new_exists and "--create" not in flags:
        log_error(f"projects/ 底下沒有 {new_key} 這個專案鍵;確定要新建就加 --create")
        return 1
    if "--yes" not in flags:
        where = f"projects/{new_key}/" + ("" if plan.new_exists else "(會新建)")
        log_info(f"把 projects/{old_key}/ 併進 {where}:")
        journal = [
            source.name if source.name == target.name else f"{source.name} → {target.name}"
            for source, target in plan.journal
        ]
        _show(f"  日誌 {len(journal)} 項:", journal)
        moves = [source.relative_to(plan.old).as_posix() for source, _ in plan.moves]
        _show(f"  筆記 {len(moves)} 項:", moves)
        if plan.kept:
            log_warn(f"新鍵已有同名的 {len(plan.kept)} 項,會留在舊鍵等人合併:")
            for source in plan.kept[:_SHOWN]:
                print(f"    {source.relative_to(plan.old).as_posix()}")
        if not (plan.journal or plan.moves or plan.kept):
            log_info("  舊鍵是空的,只會刪掉這個資料夾")
        log_info("這是預覽,沒有搬任何檔;加 --yes 才搬")
        return 0
    lines = memory_journal.merge_project_keys(old_key, new_key, create="--create" in flags)
    for line in lines:
        (log_warn if "請手動合併" in line else log_info)(line)
    log_success(
        f"已把 projects/{old_key}/ 併進 projects/{new_key}/;"
        f"用 {ENTRYPOINT} memory push 審過再提交"
    )
    log_info(
        f"日誌連結還指著舊鍵的專案:現在算出的鍵已是新鍵的,下次 {ENTRYPOINT} memory adopt"
        f"(或每晚排程)會改連過去;在那個專案裡跑 {ENTRYPOINT} memory status 可以確認"
    )
    return 0
