"""acg hooks: this machine's own hooks, and the ones shared with Codex and Antigravity."""

from pathlib import Path

from ..apply_consent import take_accept
from ..console import log_error, log_header, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

USAGE = (
    f"Usage: {ENTRYPOINT} hooks <list|enable <名稱>|disable <名稱>|"
    "share [<編號> --name <名稱> [--to both|codex|agy]]|unshare <名稱>|sync [--dry-run] [--accept <代碼>]>"
)


def run_hooks(args: list[str]) -> int:
    from .. import hooks

    action = args[0] if args else "list"
    rest = args[1:]
    try:
        if action == "list" and not rest:
            return _list()
        if action == "share":
            return _share(rest)
        if action == "unshare" and len(rest) == 1:
            return _unshare(rest[0])
        if action == "sync":
            rest, accept = take_accept(rest)
            if rest in ([], ["--dry-run"]):
                return _sync(dry_run=bool(rest), accept=accept)
        if action in {"enable", "disable"} and len(rest) == 1:
            hook = hooks.REGISTRY.get(rest[0])
            if hook is None:
                log_error(f"沒有這個 hook:{rest[0]}")
                log_info(f"可用的:{', '.join(hooks.REGISTRY)}")
                return 1
            if hook.name == "handoff-reminder":
                # 除了 hook 還要管 statusLine 包裝,只有這個入口兩邊都寫
                from .memory_handoff import _handoff_remind

                return _handoff_remind([action])
            log_header(f"{action.capitalize()} {hook.name}")
            on = hooks.configure(hook, action == "enable")
            if on:
                log_success(f"{hook.name} 已安裝;開新會話後生效")
            else:
                log_info(f"{hook.name} 已移除")
            return 0
    except (OSError, RuntimeError, ValueError) as exc:
        log_error(str(exc))
        return 1
    log_error(USAGE)
    return 1


def _list() -> int:
    from .. import hooks

    log_header("Claude Code hooks")
    for hook, on in hooks.states():
        mark = "✓" if on else "—"
        print(f"  {mark} {hook.name}")
        print(f"      {hook.summary}")
    log_info(
        "這些 hook 只裝在這台:它們指向本機的執行檔,所以不會同步到其他機器"
    )
    log_info(f"安裝:{ENTRYPOINT} hooks enable <名稱>")
    _list_shared()
    _list_waiting()
    return 0


def _list_shared() -> None:
    from .. import hooks, shared_hooks

    log_header("Shared hooks(Claude Code 寫一次,同步給 Codex 與 Antigravity)")
    defined, broken = shared_hooks.load_readable()
    builtin = shared_hooks.builtin_hooks()
    for reason in broken:
        # 壞掉的定義會讓 apply 停下來,不會默默把它從各工具移除
        log_error(f"{reason};修好之前 apply 會停在這裡")
    if not defined and not broken and not builtin:
        log_info(f"還沒有共用的 hook;分享 Claude Code 的 hook:{ENTRYPOINT} hooks share")
        return
    untrusted = set()
    for hook in [*defined, *builtin]:
        matcher = f" [{hook.matcher}]" if hook.matcher else ""
        tag = ""
        if shared_hooks.is_quota(hook.name):
            tag = "  (acg 內建：額度用完自動換帳號，有兩個以上 Codex 帳號與 /proc 時裝上)"
        elif shared_hooks.is_sidebar(hook.name):
            tag = "  (acg 內建：側欄依 context／用量變色，找得到 herdr 時裝上)"
        elif shared_hooks.is_builtin(hook.name):
            tag = f"  (acg 內建,跟著 {hooks.MEMORY_ENTRY.name} hook 裝上與移除)"
        print(f"  {hook.name}  {hook.event}{matcher}{tag}")
        print(f"      {hook.command}")
        for tool, label in (("codex", "Codex"), ("agy", "Antigravity")):
            reason = hook.unsupported(tool)
            print(f"      {label}:{'—  ' + reason if reason else '✓'}")
        if not hook.unsupported("codex"):
            untrusted.update(
                home for home in shared_hooks.codex_homes()
                if (home / "hooks.json").is_file() and not shared_hooks.codex_trusted(home, hook)
            )
    if defined or builtin:
        log_info(f"apply 時寫進各工具;改了定義或分享新的之後跑一次 {ENTRYPOINT} apply")
    if not defined and not broken:
        log_info(f"還沒有自己分享的 hook;分享 Claude Code 的 hook:{ENTRYPOINT} hooks share")
    for home in sorted(untrusted):
        log_warn(
            f"Codex({home.name})尚無這些 hook 的信任紀錄。"
            f"執行 {ENTRYPOINT} apply codex 後可用 /hooks 檢查"
        )


def _list_waiting() -> None:
    """Every hook Codex holds back, a plugin's included; the shared list above only knows acg's own."""
    from ..codex_hook_trust import review_state

    for account in review_state():
        if account["waiting"] is None:
            log_warn(f"Codex({account['home']})問不到 hook 的核准狀態")
        elif account["waiting"]:
            log_warn(f"Codex({account['home']})有 hook 待審:{'、'.join(account['waiting'])}。"
                     "在這個帳號的 Codex 用 /hooks 審查;沒審查前派工會停在那個畫面")


def _sync(*, dry_run: bool, accept: "str | None" = None) -> int:
    """Rewrite the shared hooks in Codex and Antigravity, and nothing else.

    A shared hook changed in the data repository reaches them only through
    apply, which also rewrites settings, rules and skills. After a pull that
    changed only a hook that is too much to ask for: the stale command keeps
    running against a path the new skills no longer have. It asks the way
    apply does: a hook that changed is a command nobody here has seen.
    """
    from .. import shared_hooks
    from ..apply_consent import agree, code, shared_hook_items
    from ..locking import apply_lock
    from ..paths import tilde

    _, broken = shared_hooks.load_readable()
    for reason in broken:
        log_error(f"{reason};修好之前不能同步")
    if broken:
        return 1
    pending = [path for tool in ("codex", "agy") for path in shared_hooks.pending_projection(tool)]
    if not pending:
        log_success("Codex 與 Antigravity 的共用 hook 已經是最新的")
        return 0
    if dry_run:
        for path in pending:
            log_info(f"會改寫 {tilde(path)}")
        return 0
    shown = shared_hook_items(["codex", "agy"])
    if not agree(shown, accept=accept):
        return 1
    with apply_lock():
        if code(shared_hook_items(["codex", "agy"])) != code(shown):
            log_error("共用 hook 在等你回答時變了,什麼都沒有改;請再跑一次")
            return 1
        changed = shared_hooks.project_tools(["codex", "agy"])
    for path in changed:
        log_success(f"shared hooks → {tilde(path)}")
    log_info("只動了 hook 檔;設定、規則、技能沒有碰")
    from ..remember_hosts import codex_review_lines

    changed_homes = {path.parent for path in map(Path, changed)}
    for line in codex_review_lines(home for home in shared_hooks.codex_homes() if home in changed_homes):
        log_warn(line)
    return 0


def _save(document: dict) -> None:
    """Write Claude Code's settings; the caller already holds the apply lock."""
    import json

    from .. import hooks, memory_paths

    memory_paths._write_text_atomic(
        hooks.settings_path(), json.dumps(document, ensure_ascii=False, indent=2) + "\n",
    )


def _share(rest: list[str]) -> int:
    from .. import hooks, shared_hooks
    from ..locking import apply_lock

    if not rest:
        candidates = shared_hooks.user_hooks(hooks.read_settings())
        log_header("Claude Code 自己的 hook(可以分享的)")
        if not candidates:
            log_info("Claude Code 的 settings.json 裡沒有自訂的 command hook")
            return 0
        for index, (event, _row_index, _entry_index, row, entry) in enumerate(candidates, 1):
            matcher = f" [{row.get('matcher')}]" if row.get("matcher") else ""
            print(f"  {index}. {event}{matcher}  {entry.get('command')}")
        log_info(f"分享第 n 個:{ENTRYPOINT} hooks share <n> --name <名稱> [--to both|codex|agy]")
        return 0
    options = _options(rest[1:])
    if options is None or not rest[0].isdigit() or "name" not in options:
        log_error(USAGE)
        return 1
    to = options.get("to", "both")
    if to not in shared_hooks.TARGETS:
        log_error(f"--to 只能是 {'|'.join(shared_hooks.TARGETS)}")
        return 1
    # 讀、改、寫都在同一把鎖裡:跟 apply 或另一個 share 交錯時,不會拿舊的內容蓋回去
    with apply_lock():
        document = hooks.read_settings()
        candidates = shared_hooks.user_hooks(document)
        number = int(rest[0])
        if not 1 <= number <= len(candidates):
            log_error(f"沒有第 {number} 個 hook;先跑 {ENTRYPOINT} hooks share 看清單")
            return 1
        event, row_index, entry_index, row, entry = candidates[number - 1]
        extra = set(entry) - {"type", "command", "timeout", "statusMessage"} - shared_hooks.CARRIED_OPTIONS
        if "args" in entry or extra:
            # 共用 hook 存不下的欄位,分享出去行為就變了,收回來也還原不了
            log_error(f"這個 hook 用了共用 hook 還不支援的欄位:{', '.join(sorted(extra | ({'args'} & set(entry))))}")
            return 1
        timeout = entry.get("timeout")
        hook = shared_hooks.SharedHook(
            name=options["name"], event=event, command=str(entry["command"]),
            matcher=str(row.get("matcher") or ""),
            timeout=timeout if isinstance(timeout, int) and timeout > 0 else 60, to=to,
            label=str(entry.get("statusMessage") or ""),
            options={key: entry[key] for key in shared_hooks.CARRIED_OPTIONS if key in entry},
        )
        path = shared_hooks.definition_path(hook.name)
        if path.exists():
            log_error(f"已經有叫 {hook.name} 的共用 hook;換個名字,或先 unshare")
            return 1
        shared_hooks.write_definition(hook)
        try:
            # 從此由 acg 投影回 Claude Code;原本那份留著會變成兩個一樣的 hook
            _save(shared_hooks.project_claude(
                shared_hooks.without_position(document, event, row_index, entry_index)
            ))
        except Exception:
            path.unlink(missing_ok=True)
            raise
    log_success(f"已分享 {hook.name} → {path}")
    for tool, label in (("codex", "Codex"), ("agy", "Antigravity")):
        reason = hook.unsupported(tool)
        if reason:
            log_warn(f"{label} 不會收到:{reason}")
    log_info(f"跑 {ENTRYPOINT} apply 寫進 Codex 與 Antigravity,再 {ENTRYPOINT} push 同步到其他機器")
    return 0


def _unshare(name: str) -> int:
    from .. import hooks, shared_hooks
    from ..locking import apply_lock

    if shared_hooks.is_sidebar(name):
        log_error(f"{name} 是 acg 內建的側欄 hook，找得到 herdr 時裝上，不能取消分享")
        return 1
    if shared_hooks.is_quota(name):
        log_error(
            f"{name} 是 acg 內建的 Codex 額度換帳號 hook,不能取消分享;"
            "有兩個以上 Codex 帳號與 /proc 時自動裝上"
        )
        return 1
    if shared_hooks.is_builtin(name):
        log_error(
            f"{name} 是 acg 內建的開場提醒,不能取消分享;"
            f"它跟著 {hooks.MEMORY_ENTRY.name} hook 裝上與移除(記憶啟用時自動裝)"
        )
        return 1
    with apply_lock():
        defined, _broken = shared_hooks.load_readable()
        hook = next((h for h in defined if h.name == name), None)
        if hook is None:
            log_error(f"沒有叫 {name} 的共用 hook")
            return 1
        # 先把它放回 Claude Code,再刪定義:中途失敗時定義還在,不會兩邊都沒有
        _save(shared_hooks.with_plain(hooks.read_settings(), hook))
        shared_hooks.delete_definition(name)
    log_success(f"已取消分享 {name};它回到 Claude Code 的 settings.json")
    log_info(f"跑 {ENTRYPOINT} apply 從 Codex 與 Antigravity 移除,再 {ENTRYPOINT} push")
    return 0


def _options(words: list[str]) -> "dict[str, str] | None":
    options: dict[str, str] = {}
    while words:
        if len(words) < 2 or words[0] not in ("--name", "--to"):
            return None
        options[words[0][2:]] = words[1]
        words = words[2:]
    return options
