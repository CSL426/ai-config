"""acg memory handoff: hand a work thread over, and the context reminder."""

import os
import shlex
from pathlib import Path

from ..console import HELP_FLAGS, log_error, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

_HANDOFF_USAGE = (
    f"Usage: {ENTRYPOINT} memory handoff "
    "[list [專案路徑] | write <線> <內容> | restart [線] [--model <id>] [--effort <level>] | "
    "name <名稱> | claim [線] | done <線> | "
    "remind [status|enable [百分比]|disable|force [百分比|off]]]"
)
_REMIND_USAGE = (
    f"Usage: {ENTRYPOINT} memory handoff remind [status|enable [百分比]|disable|force [百分比|off]]"
)


def _handoff(rest: list[str]) -> int:
    from .. import handoff as hand

    action = rest[0] if rest else "list"
    args = rest[1:]
    # 只看第一個參數:write 的內文可以提到 --help。remind 有自己的用法說明
    if action in HELP_FLAGS or (action != "remind" and args and args[0] in HELP_FLAGS):
        log_info(_HANDOFF_USAGE)
        return 0
    try:
        if action == "remind":
            return _handoff_remind(args)
        if action == "list" and len(args) <= 1:
            return _handoff_list(Path(args[0]) if args else None)
        if action == "write" and len(args) >= 2:
            from ..console import forced

            note = hand.write(args[0], " ".join(args[1:]), force=forced())
            # 記在哪個專案要講:接手的 session 從別的目錄開就會找不到
            log_success(f"已記下交接:{note.thread}(專案 {note.project})")
            others = hand.others_left_by_this_session(note)
            if others:
                # 一次收工拆成好幾條也可以,pickup 會全部接走;
                # 只是同一個主題換了名字再寫,舊的那條就會跟著被接一次
                log_info(
                    "這個 session 還有沒被接走的線:"
                    f"{'、'.join(other.thread for other in others)}。"
                    "pickup 會一起接走;同一個主題要更新就用原本的名稱"
                )
            # 接手的人用的是 /acg pickup 或一句「接著做」;這行會被 session
            # 照抄給使用者,只給指令會讓人以為得自己打。指令留著給沒有 plugin 的環境,
            # 名稱含空格時要引號,否則照著貼會被拆成多個參數
            if os.environ.get("HERDR_PANE_ID", "").strip():
                log_info(
                    "在 herdr 窗格裡:執行 acg memory handoff restart,"
                    "這一輪結束後會自動 /clear 並接手"
                )
            else:
                log_info("接手:清空對話後用 /acg pickup,或直接說「接著做」")
            log_info(
                f"沒有 plugin 時:{ENTRYPOINT} memory handoff claim "
                f"{shlex.quote(note.name)}"
            )
            return 0
        if action == "restart":
            from .. import pane_agents
            from ..handoff_restart import RestartError, _agent, pickup_command, schedule, take_setup

            try:
                args, setup = take_setup(args)
                if len(args) > 1 or any(arg.startswith("-") for arg in args):
                    log_error(_HANDOFF_USAGE)
                    return 1
                thread_arg = args[0] if args else ""
                pane = schedule(thread_arg, setup)
            except RestartError as exc:
                log_error(str(exc))
                return 1
            kind = (
                pane_agents.get_kind(str(_agent(pane).get("agent") or ""))
                or pane_agents.CLAUDE
            )
            pickup = pickup_command(thread_arg, kind)
            log_success(
                f"這一輪結束後會在 herdr 窗格 {pane} 打 {kind.new_command},"
                f"{f'換成{setup},' if setup else ''}接著 {pickup}"
            )
            if setup:
                log_info("模型或 effort 沒有生效就停在空對話,不接手;Claude 會把它們記成新對話的預設值(max 除外)")
            log_info("輸入框有字、或這一輪 30 分鐘內沒停下,就不會動作")
            return 0
        if action == "name" and len(args) == 1:
            from ..handoff_restart import RestartError
            from ..session_naming import herdr_name, schedule, valid

            name = valid(args[0])
            if not name:
                log_error("名稱要簡短(40 字以內)、不能有換行,也不能以空白、斜線或 - 開頭")
                return 1
            try:
                pane = schedule(name)
            except RestartError as exc:
                log_error(str(exc))
                return 1
            if pane:
                log_success(f"這一輪結束後會在 herdr 窗格 {pane} 打 /rename {name}")
                if herdr_name(name):
                    log_info(f"herdr 窗格名稱會改成 {herdr_name(name)}(herdr 只收英文小寫、數字、_、-)")
                else:
                    log_warn("herdr 只收英文小寫、數字、_、-,這個名稱沒有可用的字元,窗格名稱不會改")
            else:
                log_info(f"不在 herdr 窗格裡,沒辦法自動改名;請使用者自己打:/rename {name}")
            return 0
        if action == "claim" and len(args) <= 1:
            return _handoff_claim(args[0] if args else "")
        if action == "done" and len(args) == 1:
            note = hand.done(args[0])
            log_success(f"已結束:{note.thread}")
            return 0
    except (OSError, RuntimeError, ValueError) as exc:
        log_error(str(exc))
        return 1
    log_error(_HANDOFF_USAGE)
    return 1


def _handoff_claim(target: str) -> int:
    from .. import handoff as hand

    if target:
        candidates = [hand._load_or_fail(target)]
        restart_target = candidates[0].thread
    else:
        candidates = hand.own_threads()
        restart_target = ""

    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    me = hand.session_id()
    if not me and any(note.state != hand.DONE and note.author for note in candidates):
        me = hand.conversation_id()

    if hand.written_by_this_session(candidates, me):
        if pane:
            from .. import pane_agents
            from ..handoff_restart import RestartError, _agent, pickup_command, schedule

            try:
                scheduled_pane = schedule(restart_target)
            except RestartError as exc:
                log_error(str(exc))
                if "已經排了一次" in str(exc):
                    log_info("還沒認領這則交接,等已排定的清空接手完成即可")
                else:
                    log_info("還沒認領這則交接;請先清空對話再接手")
                return 1
            kind = (
                pane_agents.get_kind(str(_agent(scheduled_pane).get("agent") or ""))
                or pane_agents.CLAUDE
            )
            pickup = pickup_command(restart_target, kind)
            log_info("這條線是這段對話自己寫的,還沒清空對話就接手不會清掉 context")
            log_success(
                f"這一輪結束後會自動清空再接手(在 herdr 窗格 {scheduled_pane} "
                f"打 {kind.new_command},接著 {pickup})"
            )
            log_info("輸入框有字、或這一輪 30 分鐘內沒停下,就不會動作")
            return 0
        log_warn(
            "這條線是這段對話自己寫的(還沒清空對話);不在 herdr 窗格裡無法自動清空,請先 /clear 再接手"
        )

    # 不帶名稱就接這個 session 留下的每一條線。接走就結案:
    # 這份筆記的任務是交到下一個人手上,收工時由接手的人再寫一份
    pending = [target] if target else [note.thread for note in candidates]
    if len(pending) > 1:
        log_success(
            f"接手這個 session 留下的 {len(pending)} 條線:"
            f"{'、'.join(pending)}(都會結案,收工時再寫新的)"
        )
    # 結一條就印一條:中途停掉的話，已結案的那幾條至少都已經交到手上
    authors = []
    for waiting in pending:
        note = hand.claim(waiting)
        if len(pending) == 1:
            log_success(f"已接手:{note.thread}(這則交接已結案,收工時再寫新的)")
        print()
        if len(pending) > 1:
            print(f"════ {note.thread} ════")
        if note.project != hand.home_project():
            log_info(f"這條線記在專案 {note.project},不是這個 session 的專案")
        print(note.body, flush=True)
        authors.append(note.author)
    for author in dict.fromkeys(authors):
        _retire_author(author)
    return 0


def _retire_author(author: str) -> None:
    """Take the replaced session off /resume's list; never fail the pickup."""
    from .. import handoff as hand
    from .. import transcripts

    current = hand.session_id()
    if not transcripts.eligible(author, current):
        return
    wait = transcripts.settle_left(author)
    if wait > 0:
        # 舊 session 剛結束,remember 之類的 hook 可能還在背景讀它;
        # 背景行程開不起來就寧可不搬,也不要搶在它們讀完之前
        if transcripts.retire_later(author, current):
            log_info(f"寫交接的舊對話約 {int(wait) + 1} 秒後移到 ~/.claude/archived-sessions(/resume 不再列出)")
        else:
            log_warn("舊對話剛結束,背景程序沒開起來,這次先不封存")
        return
    moved, problem = transcripts.retire(author, current=current)
    if moved:
        log_info(
            f"寫交接的舊對話已移到 {moved[0].parent}(/resume 不再列出,要找回就搬回 projects/)"
        )
    if problem:
        log_warn(f"舊對話沒有封存:{problem}")


def _handoff_remind(args: list[str]) -> int:
    from .. import handoff_reminder as remind

    action = args[0] if args else "status"
    rest = args[1:]
    if action in HELP_FLAGS:
        log_info(_REMIND_USAGE)
        return 0
    if action == "status" and not rest:
        state = remind.status()
    elif action == "enable" and len(rest) <= 1:
        threshold = int(rest[0]) if rest else remind.DEFAULT_THRESHOLD
        state = remind.configure(True, threshold)
    elif action == "disable" and not rest:
        state = remind.configure(False)
    elif action == "force" and len(rest) <= 1:
        remind.set_force(0 if rest == ["off"] else int(rest[0]) if rest else remind.DEFAULT_FORCE)
        state = remind.status()
    else:
        log_error(_REMIND_USAGE)
        return 1
    if state["installed"]:
        log_success(f"Claude 交接提醒已啟用，門檻 {state['threshold']}%")
    elif state["enabled"]:
        log_warn("交接提醒安裝不完整，請重新執行 handoff remind enable")
    else:
        log_info("Claude 交接提醒未啟用")
    percent = remind.force_percent()
    if not percent:
        log_info("不強制寫交接（開啟：acg memory handoff remind force）")
    elif state["enabled"]:
        log_info(
            f"用到 {percent}% 時一定要先寫好交接才會結束回覆，不會清空對話"
            "（關閉：acg memory handoff remind force off）"
        )
    else:
        log_info("提醒關閉時也不會強制寫交接")
    return 0


_ARCHIVED_SHOWN = 10


def _days(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _handoff_list(cwd: "Path | None" = None) -> int:
    """List one project's threads; a path lets a session read another's."""
    from .. import handoff as hand

    if cwd is not None and not cwd.is_dir():
        raise ValueError(f"找不到這個專案目錄:{cwd}")
    # 每個 session 開工都會走這裡,所以歸檔掛在這:結束很久的線自己
    # 讓開,不必有人記得清。搬不動就算了,列表比歸檔重要
    failed: list[tuple[str, str]] = []
    try:
        archived = hand.archive_finished(failed=failed)
    except (OSError, RuntimeError) as exc:
        archived = []
        log_warn(f"這次沒整理 handoff/{hand.ARCHIVE_DIR_NAME}/:{exc}")
    # 這些檔案有進版控,不說一聲的話下次 push 會冒出沒人解釋的改名
    if archived:
        # 升級後第一次會一口氣收幾十條;全部列出來會把真正要看的清單擠掉
        shown = "、".join(archived[:_ARCHIVED_SHOWN])
        if len(archived) > _ARCHIVED_SHOWN:
            shown += f" 等 {len(archived)} 條"
        stale = hand.stale_archive_days()
        idle = f"或 {_days(stale)} 天沒人動的線" if stale > 0 else ""
        grace = hand.done_grace_hours()
        log_info(
            f"已把 {len(archived)} 條結案滿 {_days(grace)} 小時(含已被接走)的線{idle}"
            f"移到 handoff/{hand.ARCHIVE_DIR_NAME}/:{shown}"
        )
    if failed:
        names = "、".join(thread for thread, _ in failed[:_ARCHIVED_SHOWN])
        if len(failed) > _ARCHIVED_SHOWN:
            names += f" 等 {len(failed)} 條"
        log_warn(
            f"{len(failed)} 條該歸檔的線沒搬成,留在原處:{names}"
            f"(第一條的原因:{failed[0][1]})"
        )
    # 結束的線留在磁碟上當紀錄,但這裡問的是「有什麼可以接手」,
    # 把它們一起列出來只會讓人多判斷一次哪條還活著
    project = hand.home_project(cwd)
    notes = [
        note for note in hand.load_all(project)
        if note.state != hand.DONE
    ]
    # 這個 session 自己留在別的專案的線,不講的話會被當成沒有,
    # 然後去接這裡唯一一條別人的舊線
    elsewhere = hand.named_elsewhere(project) if cwd is None else []
    if not notes:
        where = f"{cwd} 這個專案" if cwd is not None else "這個專案"
        log_info(f"{where}沒有待接手的工作線")
    for note in notes:
        # 一條線放了幾天,就是該不該接它的理由;當天開的不用說
        age = hand.age_text(note)
        waited = f"  ({age})" if age else ""
        # 擱著沒動的線跟剛寫好的長得一樣,而裡面的進度可能早就被
        # 別處的工作蓋過去了。接手前該先讀一遍,不是照著做
        stale = "  ⚠ 可能已過期" if hand.is_stale(note) else ""
        print(f"  ○ {note.name}{waited}{stale}")
        print(f"    {hand.summary(note.body)}")
    for note in elsewhere:
        log_info(
            f"這個 session 在專案 {note.project} 留了一條線:{note.name};"
            "不帶名稱的 claim 會接它"
        )
    return 0
