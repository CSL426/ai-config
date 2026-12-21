"""`acg memguard`: stop labelled experiment containers before memory runs out."""

import getpass
import subprocess
import time

from .. import memguard
from ..autopush import platform_name, systemd_dir
from ..console import log_error, log_header, log_info, log_success, log_warn
from ..paths import ENTRYPOINT, scheduled_command
from ..subproc import UTF8

_USAGE = (
    "Usage: {entry} memguard <status|check|run|disable>\n"
    "       {entry} memguard enable [--threshold-gib N | --threshold-pct P] "
    "[--interval 秒] [--consecutive N] [--live | --dry-run] [--gpu-memory on|off]"
)


def unit_path():
    return systemd_dir() / f"{memguard.UNIT_NAME}.service"


def unit_text() -> str:
    command = " ".join(
        f'"{part}"' if " " in part else part for part in [*scheduled_command(), "memguard", "run"]
    )
    # 使用者服務不能設負的 OOMScoreAdjust(要 CAP_SYS_RESOURCE),所以不寫;
    # 這個行程只讀 /proc 與呼叫 docker,本身用不了多少記憶體
    return (
        "[Unit]\n"
        "Description=acg memguard: stop labelled experiment containers before memory runs out\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={command}\n"
        "Restart=always\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True, text=True, **UTF8, check=False, timeout=30,
    )


def _linger() -> "bool | None":
    try:
        done = subprocess.run(
            ["loginctl", "show-user", getpass.getuser(), "-p", "Linger"],
            capture_output=True, text=True, **UTF8, check=False, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return ("Linger=yes" in done.stdout) if done.returncode == 0 else None


def _unsupported() -> bool:
    if platform_name() == "linux":
        return False
    log_info("memguard:不適用(只支援 Linux 與 systemd 使用者服務)")
    return True


def _parse_enable(args: list) -> "tuple[dict, str]":
    """The settings the flags change, or why they cannot be read."""
    changes: dict = {}
    values = iter(args)
    for flag in values:
        name, equals, inline = flag.partition("=")
        if name in ("--live", "--dry-run"):
            if "live" in changes and changes["live"] != (name == "--live"):
                return {}, "--live 與 --dry-run 只能選一個"
            changes["live"] = name == "--live"
            continue
        kinds = {
            "--threshold-gib": ("threshold_gib", float), "--threshold-pct": ("threshold_pct", float),
            "--interval": ("interval", int), "--consecutive": ("consecutive", int),
        }
        if name == "--gpu-memory":
            raw = inline if equals else next(values, "")
            if raw not in ("on", "off"):
                return {}, f"--gpu-memory 要給 on 或 off,收到 {raw!r}"
            changes["gpu_memory"] = raw == "on"
            continue
        if name not in kinds:
            return {}, f"不認得 {flag}"
        key, kind = kinds[name]
        raw = inline if equals else next(values, "")
        try:
            changes[key] = kind(raw)
        except ValueError:
            return {}, f"{name} 要給{'整數' if kind is int else '數字'},收到 {raw!r}"
    if "threshold_gib" in changes and "threshold_pct" in changes:
        return {}, "--threshold-gib 與 --threshold-pct 只能選一個"
    if "threshold_pct" in changes:
        changes["threshold_gib"] = 0.0
    return changes, ""


def _threshold_text(settings: memguard.Settings) -> str:
    if settings.threshold_gib > 0:
        return f"{settings.threshold_gib:g} GiB"
    try:
        _, total = memguard.read_meminfo()
        value = memguard.threshold_kib(settings, total)
        return f"{value / memguard.GIB_KIB:.1f} GiB(總記憶體的 {settings.threshold_pct:g}%)"
    except (OSError, KeyError):
        return f"總記憶體的 {settings.threshold_pct:g}%"


def _enable(args: list) -> int:
    if _unsupported():
        log_error("memguard enable 只能在 Linux 上用")
        return 1
    changes, problem = _parse_enable(args)
    if problem:
        log_error(problem)
        log_info(_USAGE.format(entry=ENTRYPOINT))
        return 1
    settings, broken = memguard.load()
    for line in broken:
        log_warn(line)
    for key, value in changes.items():
        setattr(settings, key, value)
    invalid = memguard.validate(settings)
    if invalid:
        for line in invalid:
            log_error(line)
        return 1

    path = unit_path()
    text = unit_text()
    changed = not path.is_file() or path.read_text(encoding="utf-8") != text
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if _systemctl("daemon-reload").returncode != 0:
        log_error("systemctl --user daemon-reload 失敗,請手動執行")
        return 1
    started = _systemctl("enable", "--now", f"{memguard.UNIT_NAME}.service")
    if started.returncode != 0:
        log_error(f"啟用服務失敗:{(started.stderr or '').strip()}")
        return 1
    if changed:
        _systemctl("try-restart", f"{memguard.UNIT_NAME}.service")
    # 最後才存:服務每一輪都重讀設定,前面任何一步失敗時,
    # 已經在跑的服務不能因此先切到 live
    memguard.save(settings)
    log_success(
        f"memguard 已啟用,門檻 {_threshold_text(settings)},"
        f"每 {settings.interval} 秒取樣,連續 {settings.consecutive} 次才處理"
    )
    if settings.live:
        log_warn(f"真的停止模式:只會停有 {memguard.LABEL} 標籤的容器")
    else:
        log_info("乾跑模式:只記錄會停誰,不會停任何容器。確認日誌沒問題後用 --live 切換")
    if _linger() is False:
        log_warn("這個帳號沒開 Linger,重開機後服務不會自己起來;請執行 loginctl enable-linger")
    return 0


def _disable() -> int:
    if _unsupported():
        return 0
    if not unit_path().is_file():
        log_info("memguard 本來就沒有啟用")
        return 0
    stopped = _systemctl("disable", "--now", f"{memguard.UNIT_NAME}.service")
    if stopped.returncode != 0:
        # 單元檔留著,服務可能還在跑;說它停用了反而讓人以為已經安全
        log_error(f"停用服務失敗,單元檔沒有刪:{(stopped.stderr or '').strip()}")
        return 1
    unit_path().unlink(missing_ok=True)
    # 留著的心跳會讓之後的檢查以為看門狗還在
    memguard.heartbeat_path().unlink(missing_ok=True)
    if _systemctl("daemon-reload").returncode != 0:
        log_error("服務已停用、單元檔已刪,但 systemctl --user daemon-reload 失敗;請手動執行")
        return 1
    log_success("memguard 已停用(設定與日誌保留)")
    return 0


def _status() -> int:
    if _unsupported():
        return 0
    settings, problems = memguard.load()
    installed = unit_path().is_file()
    log_header("memguard")
    if installed:
        log_success("已啟用")
    else:
        log_info(f"未啟用({ENTRYPOINT} memguard enable)")
    for line in problems:
        log_warn(line)
    log_info(f"模式:{'真的停止' if settings.live else '乾跑(只記錄,不停容器)'};門檻 {_threshold_text(settings)}")
    if settings.gpu_memory:
        log_info("排序與通知會把 GPU 記憶體(nvidia-smi)算進容器用量")
    beat = memguard.read_heartbeat()
    if beat is None:
        if installed:
            log_warn("還沒有心跳:服務可能剛啟用,或沒有在跑(systemctl --user status acg-memguard)")
    else:
        age = int(time.time() - float(beat.get("ts", 0)))
        names = "、".join(beat.get("targets") or []) or "沒有"
        free = beat.get("avail_kib")
        shown = f"{free / memguard.GIB_KIB:.1f} GiB" if isinstance(free, int) else "未知"
        if memguard.is_fresh(beat):
            log_success(f"{age} 秒前取樣:MemAvailable {shown};監看的容器:{names}")
        else:
            log_warn(f"心跳已過期({age} 秒前):服務可能卡住或沒在跑;最後一次 MemAvailable {shown}")
        if beat.get("docker") not in (None, "ok"):
            log_warn(f"docker:{beat['docker']}")
        if beat.get("error"):
            log_warn(f"上次取樣失敗:{beat['error']}")
        for line in beat.get("notice") or []:
            log_info(f"危險線通知:{line}")
        action = beat.get("last_action")
        if action:
            what = action.get("stopped") or action.get("would_stop") or []
            verb = "停止了" if action.get("mode") == "live" else "乾跑會停"
            when = time.strftime("%m-%d %H:%M:%S", time.localtime(float(action.get("ts", 0))))
            log_info(f"上次行動 {when}:{verb} {'、'.join(what) or '沒有'}")
    if installed and _linger() is False:
        log_warn("這個帳號沒開 Linger,重開機後服務不會自己起來(loginctl enable-linger)")
    return 0


def _check() -> int:
    if _unsupported():
        return 0
    settings, problems = memguard.load()
    for line in problems:
        log_warn(line)
    guard = memguard.Guard(settings, memguard.DockerCli(), log=log_info)
    try:
        avail, total = memguard.read_meminfo()
    except (OSError, KeyError) as exc:
        log_error(f"讀不到 /proc/meminfo:{exc}")
        return 1
    machine = memguard.threshold_kib(settings, total)
    log_info(
        f"MemAvailable {avail / memguard.GIB_KIB:.1f} GiB,機器門檻 {machine / memguard.GIB_KIB:.1f} GiB"
    )
    try:
        targets = guard.targets(machine)
    except memguard.DockerError as exc:
        log_error(str(exc))
        return 1
    if not targets:
        log_info(f"沒有貼 {memguard.LABEL} 標籤的執行中容器")
    for target in targets:
        log_info(f"  {target.name}  門檻 {target.threshold_kib / memguard.GIB_KIB:.1f} GiB")
    ordered = guard.plan(avail, targets)
    if ordered:
        log_warn(f"這個記憶體下會依序停止:{'、'.join(t.name for t in ordered)}(check 不會真的停)")
    else:
        log_info("目前不會停止任何容器")
    return 0


def run_memguard(args: list) -> int:
    action = args[0] if args else "status"
    rest = args[1:]
    if action == "status" and not rest:
        return _status()
    if action == "check" and not rest:
        return _check()
    if action == "run" and not rest:
        if _unsupported():
            return 1
        try:
            return memguard.run()
        except KeyboardInterrupt:
            return 0
    if action == "disable" and not rest:
        return _disable()
    if action == "enable":
        return _enable(rest)
    log_error(_USAGE.format(entry=ENTRYPOINT))
    return 1
