"""One scheduled run a night: update the tools, then save memory with the new acg.

Updating and saving used to be two schedules. Bound together, the save
runs with whatever acg the update just installed, so a fix released
during the day takes effect that same night: one machine's journal sat blocked
by a false credential match for a night after the fix was already out.

Each half keeps its own switch. Saving memory and replacing executables
are different things to agree to, so turning one on never turns on the
other; the schedule exists while either is on. It is the timer autopush
has always had (unit acg-autopush, task "acg memory autopush"), so
machines that never enable updates keep running exactly what they ran.
"""

import json
import os
import subprocess

from . import autopush, paths

FEATURES = ("autopush", "autoupdate", "repos")
_LABELS = {"autopush": "每天自動上傳記憶", "autoupdate": "每天自動更新", "repos": "每晚同步 git repo"}
_PUSH_TIMEOUT = 900
# 要比 agents_restart.RESTART_BUDGET 長:砍在 /exit 與接回之間會留下空 shell
_RESTART_TIMEOUT = 1800
_REPOS_TIMEOUT = 1800


def _settings_path():
    return autopush.state_path().with_name("nightly.json")


def _load() -> dict:
    try:
        raw = json.loads(_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in raw.items() if k in FEATURES and isinstance(v, bool)} if isinstance(raw, dict) else {}


def _save(flags: dict) -> None:
    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(flags), encoding="utf-8")


def enabled(feature: str) -> bool:
    if not autopush.schedule_installed():
        return False
    value = _load().get(feature)
    if value is None:
        # 綁定之前裝的排程只會上傳,沒有設定檔就照那樣解讀
        return feature == "autopush"
    return value


def _flags() -> dict:
    return {feature: enabled(feature) for feature in FEATURES}


def turn_on(feature: str, hour: "int | None" = None) -> list:
    """Install (or move) the nightly schedule, then remember this half is wanted.

    Saved after the install so a scheduler that refuses leaves the switch
    where it was.
    """
    flags = _flags()
    lines = autopush.install(hour)
    flags[feature] = True
    _save(flags)
    return lines


def turn_off(feature: str) -> list:
    flags = _flags()
    flags[feature] = False
    others = [f for f in FEATURES if flags[f]]
    if others:
        _save(flags)
        return [f"已關閉{_LABELS[feature]};每晚排程留給{'、'.join(_LABELS[f] for f in others)}"]
    lines = autopush.uninstall()
    _save(flags)
    return lines


def run(stale_hours: float) -> int:
    """What the timer runs. Both halves always get their turn."""
    code = 0
    if enabled("autoupdate"):
        from . import autoupdate

        code = autoupdate.run(scheduled=True)
        if autoupdate.restart_sessions_enabled():
            code = max(code, _run_restart_sessions())
    if enabled("autopush"):
        code = max(code, _push_with_installed_acg(stale_hours))
    if enabled("repos"):
        # 放最後:遠端卡住也拖不到記憶上傳
        code = max(code, _run_installed(["repos", "sync"], _REPOS_TIMEOUT, "repo 同步"))
    return code


def _run_restart_sessions() -> int:
    from . import autoupdate

    label = "重開舊版 agent 窗格"
    code = _run_installed(["agents", "restart", "--stale"], _RESTART_TIMEOUT, label)
    if code == 2:
        autoupdate.record_step(autoupdate.Step(
            label, ok=True, warn=True,
            note=(
                "這個平台無法判斷窗格是否為舊版，未自動重開"
                f"（可用 {paths.ENTRYPOINT} autoupdate restart-sessions disable 關閉）"
            ),
        ))
        return 0
    if code != 0:
        autoupdate.record_step(autoupdate.Step(
            label, ok=False,
            note=f"自動重開舊版窗格失敗（結束碼 {code}）",
        ))
        return code
    autoupdate.record_step(autoupdate.Step(label, ok=True, note="已完成"))
    return 0


def _push_with_installed_acg(stale_hours: float) -> int:
    """Push through the launcher, which now points at whatever was just installed.

    Pushing in this process would use the version that started the night,
    and the point of running after the update is not to.
    """
    return _run_installed(
        ["memory", "push", "--if-stale", f"{stale_hours:g}"], _PUSH_TIMEOUT, "記憶上傳",
    )


def _run_installed(args: list, timeout: int, label: str) -> int:
    try:
        done = subprocess.run(
            [*paths.scheduled_command(), *args],
            check=False, stdin=subprocess.DEVNULL, timeout=timeout,
            env={**os.environ, "AI_CONFIG_NO_UPDATE_CHECK": "1"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        print(f"✗ {label} {timeout // 60} 分鐘內沒有結束", flush=True)
        return 1
    except OSError as exc:
        print(f"✗ 無法啟動{label}:{exc}", flush=True)
        return 1
    return done.returncode
