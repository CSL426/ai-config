"""Command-line parsing and dispatch for every acg command.

__main__ keeps usage(), the --help text, and passes it in here.
"""

import os
import subprocess
import sys
from collections.abc import Callable

from .apply_consent import take_accept
from .categories import validate_category
from .commands.apply import _init_tools, apply_tools
from .commands.maintenance import do_list, do_package, do_project, do_reset
from .commands.push import do_push
from .commands.status import show_status
from .commands.sync import do_sync
from .completion import SHELLS, render_completion
from .console import (
    CYAN,
    NC,
    log_error,
    log_info,
    log_success,
    log_warn,
    set_force,
)
from .paths import ALL_TOOLS, CONFIG_ERROR, ENTRYPOINT, SCRIPT_DIR


def resolve_tool(tool: str) -> str:
    aliases = {"antigravity": "agy", "antigravity-cli": "agy", "antigravity_cli": "agy"}
    tool = aliases.get(tool, tool)
    if tool not in ("claude", "codex", "agy", "all"):
        log_error(f"Unknown tool: {tool}")
        sys.exit(1)
    return tool


def _refresh_windows_schedules() -> None:
    """Existing tasks keep the command they were made with; rewrite them once."""
    try:
        from .autopush import refresh_windows_task
        from .keepalive_scheduler import refresh_windows_tasks

        for line in [refresh_windows_task(), *refresh_windows_tasks()]:
            if line:
                log_info(line)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        # 順手的修正不能讓 update 失敗;下次更新會再試
        log_warn(f"排程沒有改成不開視窗:{exc}")


_YES_FLAGS = ("--yes", "-y", "--force", "-f")


def _apply_mode(args: list[str]) -> int:
    """`apply mode [soft|hard]`: show or set how this machine applies."""
    from . import config, keep_local

    if len(args) > 1 or (args and args[0] not in keep_local.MODES):
        log_error(f"Usage: {ENTRYPOINT} apply mode [soft|hard]")
        return 1
    try:
        if args:
            config.save_value(keep_local.SETTING, None if args[0] == "hard" else args[0])
        current = keep_local.mode()
    except config.ConfigError as exc:
        log_error(str(exc))
        return 1
    meaning = "這台獨有的留著" if current == "soft" else "完全照共用版,多的會刪掉或停用"
    log_info(f"這台套用的方式:{current}({meaning})")
    return 0


def main(argv: "list[str] | None", usage: "Callable[[], None]") -> int:
    """Parse the arguments and run the command; usage() prints --help."""
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in {"__handoff-statusline", "__handoff-reminder"}:
        from .handoff_reminder import run_hook, run_statusline

        handler = run_statusline if args[0] == "__handoff-statusline" else run_hook
        return handler(args[1:])
    if args and args[0] == "__channel":
        # Claude Code 的 channel:stdout 是 MCP 協定通道,任何提示都不能印
        from .channel import run as run_channel

        return run_channel()
    if args and args[0] == "__agy-hook":
        # Antigravity 的 hook:stdout 只能是它讀得懂的 JSON
        from .shared_hooks import run_agy_hook

        return run_agy_hook(args[1:])
    if args and args[0] == "__retire-transcript":
        from .transcripts import run_detached

        return run_detached(args[1:])
    if args and args[0] == "__handoff-restart":
        from .handoff_restart import run_detached as restart_detached

        return restart_detached(args[1:])
    if args and args[0] == "__agy-prepare":
        from .agy_accounts import run_prepare

        return run_prepare(args[1:])
    if args and args[0] == "__helpers-watch":
        from .helper_watch import run_detached as watch_helpers

        return watch_helpers(args[1:])
    if args and args[0] == "__session-rename":
        from .session_naming import run_detached as rename_detached

        return rename_detached(args[1:])
    if args and args[0] == "__agents-restart":
        from .agents_restart import run_detached as agents_restart_detached

        return agents_restart_detached(args[1:])
    if args and args[0] == "__agents-reload-notify":
        from .agents_restart import run_notify_detached as agents_reload_notify_detached

        return agents_reload_notify_detached(args[1:])
    if args and args[0] == "__agent-sidebar":
        from .agent_sidebar import run_hook as sidebar_hook

        return sidebar_hook(args[1:])
    if args and args[0] == "__codex-quota":
        from .codex_quota import run_hook as codex_quota_hook

        return codex_quota_hook(args[1:])
    if args and args[0] == "__codex-auto-switch":
        from .codex_quota import run_detached as codex_auto_switch

        return codex_auto_switch(args[1:])
    if args and args[0] == "__rc-autostart":
        from .rc_autostart import run_detached as rc_autostart_detached

        return rc_autostart_detached(args[1:])
    if args and args[0] == "__commit-style":
        from .commit_style import run_hook

        return run_hook(args[1:])
    if args and args[0] == "__command-guard":
        from .command_guard import run_hook

        return run_hook(args[1:])
    if args and args[0] == "__memory-project-entry":
        from .memory_hooks import run

        return run(args[1:])
    if args and args[0] == "__agent-notices":
        from .session_notices import run

        return run(args[1:])
    if args and args[0] == "__git-credential":
        # 隱藏命令:git 的 credential helper 進入點,由 acg login 寫進資料庫的
        # 本地 git 設定;向 gh 拿綁定帳號的 token
        from .ghauth_helper import credential_helper_main

        return credential_helper_main(args[1:])
    if args and args[0] == "_apply-preview-worker":
        if len(args) != 2:
            return 1
        from .applyplan import worker_main

        return worker_main(args[1])
    if not args:
        if (
            "PYTEST_CURRENT_TEST" not in os.environ
            and not (SCRIPT_DIR / "claude").is_dir()
            and sys.stdin.isatty()
        ):
            from .commands.setup import run_setup

            return run_setup([])
        usage()
        return 0

    # Batch removal requires this invocation's literal --yes, even in a reused process.
    if [word for word in args if word not in _YES_FLAGS][:2] == ["agents", "prune-merged"]:
        set_force(False)
        if any(word in _YES_FLAGS and word != "--yes" for word in args):
            log_error("agents prune-merged 只接受 --yes 確認刪除")
            return 1

    # --yes/-y 對所有指令一致,在各指令自己解析參數之前就吃掉。--force/-f 是舊名:
    # 意思一樣,只是 auto mode 看到 force 會當成破壞性操作而擋下 agent
    if any(token in _YES_FLAGS for token in args):
        set_force(True)
        args = [token for token in args if token not in _YES_FLAGS]
        if not args:
            usage()
            return 0

    cmd = args[0]
    if cmd in ("help", "--help", "-h"):
        if len(args) > 1:
            log_error(f"Unexpected arguments: {' '.join(args[1:])}")
            return 1
        usage()
        return 0
    if cmd == "setup":
        from .commands.setup import run_setup

        return run_setup(args[1:])
    if cmd == "update":
        if args[1:] in (["--help"], ["-h"]):
            # 不攔的話 --help 會被當成版本號,真的去下載一個叫 --help 的版本
            log_info(f"Usage: {ENTRYPOINT} update [version] | update channel [stable|preview]")
            return 0
        if args[1:2] == ["channel"] and len(args) <= 3:
            from .commands.update import set_update_channel, update_channel

            if len(args) == 3:
                try:
                    synced = set_update_channel(args[2])
                except (OSError, RuntimeError, ValueError) as exc:
                    log_error(str(exc))
                    return 1
                if synced:
                    log_info(
                        "saved in the data repository (claude/update-channel.json); "
                        f"run `{ENTRYPOINT} push claude` so the other machines follow it"
                    )
                else:
                    log_info(
                        "the data repository has no claude/ directory: "
                        "the channel is saved on this machine only"
                    )
            log_info(f"update channel: {update_channel()} (stable: tested releases; preview: every new one)")
            return 0
        if len(args) > 2:
            log_error(f"Usage: {ENTRYPOINT} update [version]")
            return 1
        from .commands.update import run_update

        return run_update(args[1] if len(args) == 2 else None)
    if cmd == "__claude-plugin":
        # 隱藏命令:安裝腳本第一次裝好後呼叫,讓 Claude Code 直接有 /acg
        from .commands.update import _update_plugin

        _update_plugin()
        return 0
    if cmd == "__refresh-hooks":
        # 隱藏命令:update 換完執行檔後,由新版來修 hook 與資料庫的綁定
        from .commands.update import _refresh_after_update

        _refresh_after_update()
        _refresh_windows_schedules()
        return 0
    if cmd == "__nightly":
        # 隱藏命令:每晚排程的進入點,先更新(若開啟)再上傳記憶(若開啟)
        from .nightly import run as run_nightly

        stale = 12.0
        if args[1:2] == ["--if-stale"] and len(args) == 3:
            stale = float(args[2])
        return run_nightly(stale)
    if cmd == "__update-check":
        # 隱藏命令:被動更新檢查的背景行程進入點
        from .commands.update import run_update_check_refresh

        return run_update_check_refresh()
    if cmd in ("version", "--version", "-V"):
        if len(args) != 1:
            log_error(f"Usage: {ENTRYPOINT} version")
            return 1
        from .version import current_version

        installed_version = current_version()
        if installed_version is None:
            log_error("Could not determine the installed ai-config version")
            return 1
        print(f"ai-config (acg) {installed_version}")
        return 0
    if cmd == "completion":
        if len(args) != 2 or args[1] not in SHELLS:
            log_error(f"Usage: {ENTRYPOINT} completion <bash|powershell>")
            return 1
        print(render_completion(args[1]), end="")
        return 0
    # 來源是專案本身,不讀資料庫,所以 setup 之前也能跑
    if cmd == "skill" and args[1:2] == ["sync"]:
        from .project_skills import run_skill_sync

        return run_skill_sync(
            args[2:], f"Usage: {ENTRYPOINT} skill sync [project-dir] [--check]",
        )

    if cmd == "skill" and args[1:] in ([], ["guide"]):
        from .guide import render_guide

        print(render_guide(), end="")
        return 0

    # config 是唯讀總覽,未設定時也要能跑
    if cmd == "config":
        if len(args) != 1:
            log_error(f"Usage: {ENTRYPOINT} config")
            return 1
        from .commands.info import run_config_info

        return run_config_info()

    if cmd == "agents":
        from .commands.agents import run_agents

        return run_agents(args[1:])

    if cmd == "apps":
        from .commands.apps import run_apps

        return run_apps(args[1:])

    # gui 放在設定檢查之前:未設定時 GUI 內建首次設定表單
    if cmd in ("gui", "desktop"):
        if args[1:] == ["--shortcut"]:
            from .desktop import create_desktop_shortcut

            return create_desktop_shortcut()
        rest, wait, browser, port = list(args[1:]), False, False, 0
        while rest:
            flag = rest.pop(0)
            if flag == "--wait":
                wait = True
            elif flag == "--browser":
                browser = True
            # 0 會被當成「沒指定」,放到背景就看不到網址;要隨機埠就別給 --port
            elif flag == "--port" and rest and rest[0].isdigit() and 0 < int(rest[0]) < 65536:
                port = int(rest.pop(0))
            else:
                log_error(
                    f"Usage: {ENTRYPOINT} {cmd} [--shortcut] [--wait] [--browser] [--port <埠>]"
                )
                return 1
        from .desktop import detach_and_run_gui, run_gui

        # 預設放進背景,讓終端機立刻拿回控制權;--wait 保留前景模式,
        # 錯誤訊息才看得到。指定埠號多半是要給 SSH 轉發,網址要印在前景
        if not wait and not port and detach_and_run_gui():
            return 0
        return run_gui(browser=browser or bool(port), port=port)

    if CONFIG_ERROR:
        log_error(CONFIG_ERROR)
        log_info(f"Run {ENTRYPOINT} setup to replace the invalid configuration")
        return 1
    if "PYTEST_CURRENT_TEST" not in os.environ and not (SCRIPT_DIR / "claude").is_dir():
        log_error(
            f"Repository configuration directory not found at {SCRIPT_DIR}.\n"
            f"Run {ENTRYPOINT} setup to configure and verify your data repository."
        )
        return 1

    if cmd == "skill":
        from .commands.skill import run_skill

        return run_skill(args[1:])

    if cmd == "share":
        share_usage = f"Usage: {ENTRYPOINT} share <skill> [--to both|codex|agy]"
        rest, name, target = args[1:], None, "both"
        while rest:
            token = rest.pop(0)
            if token == "--to":
                if not rest:
                    log_error(f"--to requires a target\n{share_usage}")
                    return 1
                target = rest.pop(0)
            elif token.startswith("--"):
                log_error(f"Unknown option: {token}\n{share_usage}")
                return 1
            elif name is None:
                name = token
            else:
                log_error(share_usage)
                return 1
        if name is None:
            log_error(share_usage)
            return 1
        from .commands.share import run_share

        return run_share(name, target)

    if cmd == "login":
        if len(args) > 2:
            log_error(f"Usage: {ENTRYPOINT} login [account|--unbind]")
            return 1
        from .commands.login import run_login

        return run_login(args[1] if len(args) == 2 else None)

    if cmd == "memory":
        from .commands.memory import run_memory

        return run_memory(args[1:])

    if cmd == "versions":
        from .commands.update import run_update_list

        return run_update_list()

    if cmd == "hooks":
        from .commands.hooks import run_hooks

        return run_hooks(args[1:])

    if cmd == "msg":
        from .commands.msg import run_msg

        return run_msg(args[1:])
    if cmd == "keepalive":
        from .commands.keepalive import run_keepalive

        return run_keepalive(args[1:])

    if cmd == "memguard":
        from .commands.memguard import run_memguard

        return run_memguard(args[1:])

    if cmd == "autoupdate":
        from .commands.autoupdate import run_autoupdate

        return run_autoupdate(args[1:])

    if cmd == "repos":
        from .commands.repos import run_repos

        return run_repos(args[1:])

    if cmd == "waiting":
        from .commands.waiting import run_waiting

        return run_waiting(args[1:])

    if cmd == "site":
        from .commands.site import run_site

        return run_site(args[1:])

    if cmd == "ignore-skills":
        if len(args) > 2:
            log_error(f"Usage: {ENTRYPOINT} ignore-skills [tool]")
            return 1
        from .commands.status import run_ignore_skills

        return run_ignore_skills(args[1] if len(args) == 2 else "all")

    if cmd == "unshare":
        unshare_usage = (
            f"Usage: {ENTRYPOINT} unshare <skill> [--from both|codex|agy]"
        )
        rest, name, target = args[1:], None, None
        while rest:
            token = rest.pop(0)
            if token == "--from":
                if not rest:
                    log_error(f"--from requires a target\n{unshare_usage}")
                    return 1
                target = rest.pop(0)
            elif token.startswith("--"):
                log_error(f"Unknown option: {token}\n{unshare_usage}")
                return 1
            elif name is None:
                name = token
            else:
                log_error(unshare_usage)
                return 1
        if name is None:
            log_error(unshare_usage)
            return 1
        from .commands.share import run_unshare

        return run_unshare(name, target)

    if cmd == "deploy":
        from .commands.deploy import run_deploy, run_undeploy

        deploy_usage = (
            f"Usage: {ENTRYPOINT} deploy [project-dir] "
            f"[--profile <name>] [--save-as <name>] | --remove"
        )
        rest, profile, save_as, remove = args[1:], None, None, False
        positional: list[str] = []
        while rest:
            token = rest.pop(0)
            if token in ("--profile", "--save-as"):
                if not rest:
                    log_error(f"{token} requires a name\n{deploy_usage}")
                    return 1
                if token == "--profile":
                    profile = rest.pop(0)
                else:
                    save_as = rest.pop(0)
            elif token == "--remove":
                remove = True
            elif token.startswith("--"):
                log_error(f"Unknown option: {token}\n{deploy_usage}")
                return 1
            else:
                positional.append(token)
        if len(positional) > 1:
            log_error(deploy_usage)
            return 1
        if profile is not None and save_as is not None:
            log_error("--profile and --save-as cannot be combined")
            return 1
        if remove:
            if profile is not None or save_as is not None:
                log_error("--remove takes no --profile or --save-as")
                return 1
            return run_undeploy(positional[0] if positional else None)

        return run_deploy(
            positional[0] if positional else None,
            profile=profile,
            save_as=save_as,
        )

    if cmd == "package":
        if len(args) > 2:
            log_error(f"Unexpected arguments: {' '.join(args[2:])}")
            return 1
        skill_name = args[1] if len(args) > 1 else None
        return 0 if do_package(skill_name) else 1

    if cmd in ("list", "reset") and len(args) > 1:
        log_error(f"Unexpected arguments: {' '.join(args[1:])}")
        return 1

    accept = None
    if cmd in ("apply", "project"):
        try:
            args, accept = take_accept(args)
        except ValueError as exc:
            log_error(str(exc))
            return 1

    apply_mode: str | None = None
    if cmd == "apply":
        if args[1:2] == ["mode"]:
            return _apply_mode(args[2:])
        flags = [token for token in args if token in ("--soft", "--hard")]
        if len(flags) > 1:
            log_error("--soft 和 --hard 只能給一個")
            return 1
        args = [token for token in args if token not in flags]
        apply_mode = flags[0].removeprefix("--") if flags else None

    category = "all"
    if cmd in ("init", "apply", "status"):
        remaining = iter(args[1:])
        positional = []
        category_seen = False
        for token in remaining:
            if token == "--category":
                if category_seen:
                    log_error("Repeated --category")
                    return 1
                category_seen = True
                category = next(remaining, "")
                try:
                    validate_category(category)
                    if cmd != "apply" and category not in ("all", "herdr"):
                        raise ValueError(f"Unknown {cmd} category: {category}")
                except ValueError as exc:
                    log_error(str(exc))
                    return 1
            elif token.startswith("-"):
                log_error(f"Unknown {cmd} option: {token}")
                return 1
            else:
                positional.append(token)
        if len(positional) > 1:
            log_error(f"Only one {cmd} tool is accepted")
            return 1
        args = [cmd, *positional]

    allow_secrets = False
    overwrite_newer = False
    positional: list[str] = []
    for token in args[1:]:
        if cmd == "push" and token == "--allow-secrets":
            allow_secrets = True
        elif cmd == "push" and token == "--overwrite-newer":
            overwrite_newer = True
        else:
            positional.append(token)
    tool = positional[0] if positional else "all"
    if len(positional) > 1:
        log_error(f"Unexpected arguments: {' '.join(positional[1:])}")
        return 1
    if cmd == "push" and tool == "memory":
        from .push_preflight import MEMORY_SCOPE

        return do_push(MEMORY_SCOPE, allow_secrets=allow_secrets)
    tool = resolve_tool(tool)
    if category == "herdr":
        if tool != "all":
            log_error("The herdr category requires the all scope")
            return 1
        if cmd == "init":
            return 0 if _init_tools(tool, category=category) else 1
        if cmd == "apply":
            return 0 if apply_tools(
                [], category=category, include_herdr=True, accept=accept,
            ) else 1
        return 0 if show_status(tool, category=category) else 1

    if cmd == "init":
        if not _init_tools(tool):
            return 1
        print()
        log_success(f"Init complete. Review with: {CYAN}{ENTRYPOINT} status{NC}")
    elif cmd == "apply":
        selected = [t for t in ALL_TOOLS if tool in ("all", t)]
        if not apply_tools(
            selected, category=category, include_herdr=tool == category == "all", accept=accept,
            mode=apply_mode,
        ):
            return 1
        from .hooks import refresh_all

        refresh_all()
        print()
        log_success(f"Apply complete. Verify with: {CYAN}{ENTRYPOINT} status{NC}")
    elif cmd == "project":
        if not do_project(tool, accept=accept):
            return 1
    elif cmd in ("pull", "sync"):
        code = do_sync(tool)
        if code != 0:
            return code
    elif cmd == "push":
        code = do_push(tool, allow_secrets=allow_secrets, overwrite_newer=overwrite_newer)
        if code != 0:
            return code
    elif cmd == "status":
        if show_status(tool) is False:
            return 1
    elif cmd == "list":
        do_list()
    elif cmd == "reset":
        if not do_reset():
            return 1
    else:
        log_error(f"Unknown command: {cmd}")
        print()
        usage()
        return 1

    from .autopush import opportunistic_push
    from .commands.update import maybe_notify_update

    maybe_notify_update()
    # 沒有排程的機器靠這裡兜底;裝了排程就完全不做事
    opportunistic_push()
    return 0
