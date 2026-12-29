"""apply / init commands: deploy repo config to tool homes, or gather it back."""

from pathlib import Path
from typing import Protocol

from .. import applied_state, apply_consent, herdr, keep_local, shared_hooks
from ..backup import create_backup
from ..categories import validate_category
from ..claude_synced import record_left_out
from ..console import log_error, log_success, log_warn
from ..instructionblocks import prepare_instruction_blocks
from ..links import preflight_windows_links
from ..locking import apply_lock
from ..paths import ALL_TOOLS, tilde, tool_home
from ..safety import assert_tool_destinations_safe
from ..staging import staged_projections
from ..tools import agy, claude, codex


class ToolModule(Protocol):
    """What apply and init call on each tool module.

    Each module is checked against this where _TOOLS names it, so one that
    drops a function or changes its signature fails the type check.
    """

    def stage_projection(self, dst: Path, /, *, category: str = "all") -> None: ...
    def apply_internal(self, src: Path, dst: Path, /, *, category: str = "all") -> None: ...
    def preflight_init(self) -> bool: ...
    def init(self) -> bool: ...


_claude: ToolModule = claude
_codex: ToolModule = codex
_agy: ToolModule = agy
_TOOLS: dict[str, ToolModule] = {"claude": _claude, "codex": _codex, "agy": _agy}
_HEADERS = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity CLI"}


def apply_tools(
    tools: list[str], *, category: str = "all", include_herdr: bool = False,
    accept: "str | None" = None, mode: "str | None" = None,
) -> bool:
    """Deploy to these tools, after a yes for anything new that can run.

    ``accept`` is the code of a list shown earlier, for a run with no terminal.
    ``mode`` is soft (keep what only this machine has) or hard (mirror the
    repository); None uses this machine's own setting.
    """
    validate_category(category)
    if (not tools and not include_herdr) or any(tool not in ALL_TOOLS for tool in tools):
        raise ValueError("Invalid apply tool scope")
    snapshot = None
    herdr_change = None
    herdr_ok = True
    try:
        if not tools and herdr.plan() is None:
            return True
        soft = keep_local.is_soft(mode)
        with staged_projections(tools, _TOOLS, _HEADERS, category=category) as stages:
            before = keep_local.fingerprint(tools) if soft else ""
            if soft:
                keep_local.fold_all(stages, category=category)
            assert_tool_destinations_safe(tools, stages, category=category)
            prepare_instruction_blocks(stages, category=category)
            preflight_windows_links(tools, category=category)
            herdr_change = herdr.plan() if include_herdr else None
            hooked = shared_hooks.with_followers(tools)
            shown = apply_consent.collect(
                tools, stages, category=category, herdr_change=herdr_change, hook_tools=hooked,
            )
            if not apply_consent.agree(shown, accept=accept):
                return False
            # 問的時候不佔著鎖;拿到鎖之後再比一次,同意的就是要裝的
            with apply_lock():
                herdr_change = herdr.plan() if include_herdr else None
                current = apply_consent.collect(
                    tools, stages, category=category, herdr_change=herdr_change, hook_tools=hooked,
                )
                if apply_consent.code(current) != apply_consent.code(shown):
                    raise RuntimeError("清單在等你回答時變了,什麼都沒有改;請再跑一次")
                if soft and keep_local.fingerprint(tools) != before:
                    raise RuntimeError("這台的設定在等你回答時變了,什麼都沒有改;請再跑一次")
                extra = (
                    [("herdr", herdr.CONFIG, herdr_change.herdr.config)]
                    if herdr_change and herdr_change.writes_config else []
                )
                snapshot = create_backup(
                    tools, stages, category=category, extra_destinations=extra,
                )
                for tool in tools:
                    home_dir = tool_home(tool)
                    home_dir.mkdir(parents=True, exist_ok=True)
                    _TOOLS[tool].apply_internal(stages[tool], home_dir, category=category)
                    if tool == "claude" and category in ("all", "skills"):
                        # init 要知道哪些是 apply 故意沒裝的,不是使用者刪掉的;
                        # 裝完 Claude 就記,後面別的工具失敗也不會漏記
                        record_left_out(claude.skills_left_out(stages["claude"]))
                if category in ("all", "settings"):
                    _project_shared_hooks(hooked)
                if herdr_change:
                    herdr.write_config(herdr_change)
                    herdr_ok = herdr.finish(herdr_change)
    except Exception as exc:  # noqa: BLE001 - top-level guard must not crash
        log_error(f"Failed to apply config: {exc}")
        if snapshot is not None:
            log_warn(
                "Live config may be partially updated. "
                f"Restore from backup if needed: {snapshot}"
            )
        return False
    if category == "all":
        # 只套一部分時,其餘部分可能還是舊的,不算跟資料庫一致
        applied_state.record(tools, applied=True)
    if herdr_change and herdr_ok:
        applied_state.record(["herdr"])
    return herdr_ok


def _project_shared_hooks(tools: list[str]) -> None:
    """Codex and Antigravity keep hooks outside what apply mirrors; Claude's ride in settings.json."""
    for path in shared_hooks.project_tools(tools):
        log_success(f"shared hooks → {tilde(path)}")


def apply_tool(tool: str, *, category: str = "all") -> bool:
    return apply_tools([tool], category=category)

def _selected_tools(tool: str) -> list[str]:
    return [name for name in ALL_TOOLS if tool == "all" or tool == name]


def _init_tools(tool: str, *, category: str = "all") -> bool:
    selected = [] if category == "herdr" else _selected_tools(tool)
    try:
        if len(selected) > 1:
            for selected_tool in selected:
                if not _TOOLS[selected_tool].preflight_init():
                    return False
        ok = True
        for selected_tool in selected:
            ok = _TOOLS[selected_tool].init() and ok
        if ok and tool == "all":
            herdr.gather()
        return ok
    except Exception as exc:  # noqa: BLE001 - top-level guard must not crash
        log_error(str(exc))
        return False
