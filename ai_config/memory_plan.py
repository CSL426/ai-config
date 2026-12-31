"""Read-only plans for memory lifecycle changes.

Plans inspect the same inputs as the mutations. They never execute a mutation
against temporary paths: journal collision names depend on the real directory.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

from . import memory_hooks, memory_index, memory_journal, memory_paths

ACTIONS = frozenset({"enable", "disable", "adopt", "release"})


@dataclass
class MemoryPlan:
    action: str
    project: Path | None
    changes: list[dict] = field(default_factory=list)
    relevant_paths: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    relevant_values: dict = field(default_factory=dict)
    # 子目錄自己的日誌;adopt 時併進上層專案的日誌
    nested: Path | None = None
    # False:不動舊時代的 .remember(每晚排程);手動 adopt 才搬
    old_journals: bool = True

    def change(
        self,
        operation: str,
        destination: Path,
        reason: str,
        *,
        source: Path | None = None,
        target: Path | None = None,
        tool: str = "all",
        shared: bool = False,
    ) -> None:
        physical = target or destination
        self.changes.append(
            {
                "category": "memory",
                "tool": tool,
                "operation": operation,
                "source": str(source) if source is not None else None,
                "destination": str(destination),
                "physical_target": str(physical),
                "shared": shared,
                "reason": reason,
            }
        )
        self.relevant_paths.extend(
            path for path in (source, destination, physical) if path is not None
        )


def _settings_change(
    result: MemoryPlan, hooks_text: str | None, *, enabling: bool, reason: str,
) -> None:
    """One entry for settings.json: the journal hook plus the handoff reminder.

    hooks_text is the file after the journal hook step (None: no file).
    Execution does the same two steps in the same order, so the preview
    is what lands.
    """
    from . import handoff_reminder

    path = memory_hooks.settings_path()
    updated = hooks_text
    try:
        document = json.loads(hooks_text) if hooks_text is not None else {}
        after, threshold = handoff_reminder.follow_memory(document, enabling)
    except ValueError as exc:
        result.warnings.append(f"交接提醒不會跟著調整:{exc}")
    else:
        if threshold is not None:
            note = f"開啟交接提醒(門檻 {threshold}%)" if enabling else "移除交接提醒"
            reason = f"{reason}；{note}" if reason else note
            updated = (json.dumps(after, ensure_ascii=False, indent=2) + "\n"
                       if after or enabling else None)
    if reason:
        _text_change(result, path, updated, reason, tool="claude")


def _text_change(
    result: MemoryPlan,
    path: Path,
    updated: str | None,
    reason: str,
    *,
    tool: str = "all",
    target: Path | None = None,
) -> None:
    actual = target or path
    current = memory_paths._read_text(actual) if actual.exists() else None
    if current == updated:
        return
    operation = (
        "delete" if updated is None else "modify" if current is not None else "add"
    )
    result.change(
        operation,
        path,
        reason,
        target=actual,
        tool=tool,
        shared=actual != path,
        source=actual if current is not None else None,
    )


def _ignore_change(result: MemoryPlan) -> None:
    path = memory_paths.memory_dir() / ".gitignore"
    current = memory_paths._read_text(path)
    lines = [line for line in current.splitlines() if line != "journal/"]
    if "/journal/" not in lines:
        lines.append("/journal/")
        _text_change(result, path, "\n".join(lines) + "\n", "排除本機日誌與連結")


def _index_and_link(result: MemoryPlan) -> None:
    if not memory_paths.index_path().is_file():
        _text_change(
            result, memory_paths.index_path(), memory_index.INDEX_TEMPLATE, "建立共用記憶索引"
        )
        topics = memory_paths.memory_dir() / memory_paths.TOPICS_NAME
        if not topics.exists():
            result.change("mkdir", topics, "建立全域主題目錄")
    if memory_paths.link_state()[0] == "missing":
        result.change(
            "link",
            memory_paths.MEMORY_LINK,
            "三個工具共用的記憶入口",
            source=memory_paths.memory_dir(),
            target=memory_paths.memory_dir(),
            shared=True,
        )


def _journal_config(result: MemoryPlan, *, remove: bool = False) -> None:
    import json

    state, _value = memory_journal.journal_config_state()
    config = memory_paths._read_user_config() or {}
    if remove:
        if state != "ours":
            return
        config.pop("data_dir", None)
        updated = (
            json.dumps(config, ensure_ascii=False, indent=2) + "\n" if config else None
        )
    else:
        if state == "ours":
            return
        config["data_dir"] = memory_journal.JOURNAL_TEMPLATE
        updated = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    _text_change(
        result,
        memory_paths.REMEMBER_USER_CONFIG,
        updated,
        "更新 remember data_dir",
        tool="claude",
    )


def _rules(result: MemoryPlan, *, enabling: bool) -> None:
    for path in memory_paths.instruction_paths():
        target = memory_paths.rules_target(path)
        current = memory_paths._read_text(target)
        if enabling:
            updated = memory_paths.with_block(current)
        elif not memory_paths.has_block(current):
            continue
        else:
            updated = memory_paths.without_block(current)
        tool = "codex" if path.name == "AGENTS.md" else "claude"
        reason = "安裝 acg 管理規則" if enabling else "移除 acg 管理規則，保留其他內容"
        if target != path:
            reason += "；此檔案亦由 Claude 使用"
        if path.is_relative_to(memory_paths.SCRIPT_DIR):
            reason += "；修改資料來源，不包含在 memory push"
        _text_change(result, path, updated, reason, tool=tool, target=target)

    if enabling and memory_paths.agy_present() and not memory_paths.agy_rules_current():
        path = memory_paths.agy_rules_path()
        result.change(
            "modify" if path.exists() else "add", path, "引入 Claude 全域規則",
            tool="agy", source=path if path.exists() else None,
        )
    legacy = memory_paths.legacy_agy_rules_path()
    text = memory_paths._read_text(legacy)
    remaining = memory_paths.without_legacy_agy_block(text)
    if remaining != text:
        _text_change(result, legacy, remaining if remaining.strip() else None,
                     "移除舊版記憶區塊，保留其他內容", tool="agy")


def _journal(result: MemoryPlan) -> None:
    assert result.project is not None
    root = result.project
    link = memory_journal.journal_link(root)
    target = memory_journal.project_journal_dir(memory_paths.project_key(root))
    legacy = memory_journal.legacy_journal_dir(root)
    result.relevant_paths.extend(p for p in (link, target, legacy) if p is not None)
    state, detail = memory_journal.journal_state(root)
    if state == "foreign":
        raise RuntimeError(f"日誌連結已指向別處:{detail}")
    memory_journal._check_journal_tree(target)
    if result.action == "release":
        if state != "adopted":
            return
        result.change("unlink", link, "移除共用日誌連結", target=target)
        result.change("mkdir", link, "日誌改存本機普通目錄")
        if target.exists():
            for entry in sorted(target.iterdir()):
                result.change(
                    "move",
                    link / entry.name,
                    "搬回本機；資料庫產生 Git 刪除差異",
                    source=entry,
                )
        _entry_changes(result, root, link)
        result.warnings.append(
            "後續提交並同步會移除資料庫日誌；其他機器既有連結將受 pull 影響。Git 歷史保留。"
        )
        return
    if state == "adopted":
        # 已收編:只剩專案內的 .remember 入口可能要補
        _entry_changes(result, root, target)
        return
    if state == "rekey":
        old = Path(detail)
        result.change(
            "move", target, f"專案鍵值變了:從舊鍵值 {old.parent.name} 搬到新的", source=old,
        )
        result.change("link", link, "日誌連結改指向新鍵值", source=target, target=target)
        _entry_changes(result, root, target)
        return
    memory_journal._check_journal_tree(link)
    migrate = result.old_journals and memory_journal._is_legacy_journal(legacy)
    if migrate and legacy is not None:
        memory_journal._check_journal_tree(legacy)
    if not target.exists():
        result.change("mkdir", target, "建立可同步的專案日誌")
    # Track virtual destinations so later sources get exactly the same collision
    # suffixes as sequential real moves, including incoming .gitignore files.
    occupied = {p.name: p for p in target.iterdir()} if target.exists() else {}

    def destination(entry: Path, origin: str) -> Path:
        name = entry.name
        held = occupied.get(name)
        if name in memory_journal.RUNTIME_DIRS and entry.is_dir() and held is not None and held.is_dir():
            return memory_journal.journal_destination(target, entry, origin, held)
        candidate, number = name, 0
        while candidate in occupied:
            number += 1
            suffix = "" if number == 1 else f"-{number}"
            candidate = f"{name}.from-{origin}{suffix}"
        return target / candidate

    sources = [link] if state == "local" else []
    if migrate and legacy is not None:
        sources.append(legacy)
    for source in sources:
        for entry in sorted(source.iterdir()):
            if source == legacy and entry.name in (".gitignore", memory_journal.MIGRATED_NOTE):
                continue
            dest = destination(entry, source.parent.name)
            if dest.parent == target:
                occupied[dest.name] = entry
            result.change(
                "move",
                dest,
                "搬入可同步日誌；同名版本保留"
                if dest.name != entry.name
                else "搬入可同步日誌",
                source=entry,
            )
        if source == link:
            result.change("rmdir", link, "移除搬空的本機日誌目錄")
    ignore = target / ".gitignore"
    prior_ignore = occupied.get(".gitignore")
    if (
        prior_ignore is not None
        and prior_ignore.read_bytes() != memory_journal.JOURNAL_GITIGNORE.encode()
    ):
        dest = destination(ignore, "journal")
        result.change("move", dest, "保留原日誌忽略設定", source=ignore)
        result.change("add", ignore, "寫入日誌同步忽略設定")
    elif prior_ignore is None:
        result.change("add", ignore, "寫入日誌同步忽略設定")
    _ignore_change(result)
    if migrate and legacy is not None:
        note = legacy / memory_journal.MIGRATED_NOTE
        text = f"Memory data migrated to:\n  {target}\nThis directory is now empty; you may delete it.\n"
        _text_change(result, note, text, "記錄舊日誌搬移目的地")
    result.change(
        "link",
        link,
        "remember 繼續透過本機入口寫入專案日誌",
        source=target,
        target=target,
    )
    _entry_changes(result, root, target, migrating=migrate)


def _nested_journal(result: MemoryPlan, requested: Path) -> None:
    """A subdirectory's own journal, folded into its repository's.

    remember keys a journal to the directory Claude started in; only a
    linked worktree is sent to its main checkout. A session started in a
    repository subdirectory therefore got a journal of its own, which adopt
    resolved to the already adopted root and left behind: the nightly log
    said "已同步專案日誌" and the notes never left the machine.

    Its current journal (journal/<subdir slug>) is moved into the root's
    and replaced by a link to it, so later sessions there write straight
    into the repository's journal. An old-era <subdir>/.remember is moved
    too, unless the plan leaves old journals alone (the nightly run).
    """
    root = result.project
    assert root is not None
    if requested.resolve() == root.resolve():
        return
    link = memory_journal.journal_link(requested)
    local = link.is_dir() and not (link.is_symlink() or memory_journal.is_reparse_point(link))
    legacy = memory_journal.legacy_journal_dir(requested)
    old = result.old_journals and memory_journal._is_legacy_journal(legacy)
    if not local and not old:
        return
    target = memory_journal.project_journal_dir(memory_paths.project_key(root))
    result.nested = requested
    occupied = {entry.name: entry for entry in target.iterdir()} if target.exists() else {}
    for change in result.changes:
        planned = Path(change["destination"])
        if planned.parent == target:
            occupied[planned.name] = Path(change["source"]) if change["source"] else planned

    def move_all(source: Path, skip: tuple, reason: str) -> None:
        memory_journal._check_journal_tree(source)
        result.relevant_paths.append(source)
        origin = source.parent.name
        for entry in sorted(source.iterdir()):
            if entry.name in skip:
                continue
            held = occupied.get(entry.name)
            if entry.name in memory_journal.RUNTIME_DIRS and entry.is_dir() and held is not None and held.is_dir():
                dest = memory_journal.journal_destination(target, entry, origin, held)
            else:
                name, number = entry.name, 0
                while name in occupied:
                    number += 1
                    name = f"{entry.name}.from-{origin}" + ("" if number == 1 else f"-{number}")
                dest = target / name
                occupied[name] = entry
            result.change("move", dest, reason, source=entry)

    if local:
        move_all(link, (), "搬入子目錄的日誌")
        result.change("rmdir", link, "移除搬空的子目錄日誌")
        result.change("link", link, "子目錄的 session 直接寫進專案日誌", source=target, target=target)
    if old:
        assert legacy is not None
        move_all(legacy, (".gitignore", memory_journal.MIGRATED_NOTE), "搬入子目錄留下的舊日誌")
        _text_change(
            result, legacy / memory_journal.MIGRATED_NOTE, memory_journal.migrated_note(target),
            "記錄舊日誌搬移目的地",
        )


def _entry_changes(
    result: MemoryPlan, root: Path, target: Path, *, migrating: bool = False
) -> None:
    """<project>/.remember becomes a link to the journal shown to people."""
    entry = memory_journal.project_entry(root)
    if entry is None:
        return
    result.relevant_paths.append(entry)
    state, detail = memory_journal.project_entry_state(root, target)
    if state == "ok":
        return
    if state == "foreign":
        result.warnings.append(f"專案的 .remember 指向別處,不會更動:{detail}")
        return
    if state == "stale":
        result.change("unlink", entry, "移除舊的 .remember 連結", target=Path(detail))
    elif state == "plain":
        leftovers = [] if migrating else memory_journal._entry_leftovers(entry)
        if leftovers:
            raise RuntimeError(
                ".remember 仍有未搬移的內容:" + ", ".join(p.name for p in leftovers[:5])
            )
        result.change("rmdir", entry, "移除只剩搬移通知的 .remember 目錄")
    result.change("link", entry, "專案內直接看到日誌", source=target, target=target)
    exclude = memory_journal.project_git_exclude(root)
    if exclude is not None:
        path, text = exclude
        _text_change(result, path, text, "專案的 git 不再列出 .remember")


def plan(action: str, project: Path | None = None, *, old_journals: bool = True) -> MemoryPlan:
    """Validate and describe an operation without changing any filesystem state."""
    if action not in ACTIONS:
        raise ValueError(f"Unknown memory action: {action}")
    if action in {"adopt", "release"}:
        if project is None:
            raise ValueError("adopt/release requires an explicit project path")
        memory_paths.assert_plain_path(project, directory=True)
        if not project.is_dir():
            raise ValueError(f"Project directory does not exist: {project}")
        requested = project
        project = memory_paths.project_root(project)
        memory_paths.assert_plain_path(project, directory=True)
    elif project is not None:
        raise ValueError("enable/disable does not accept a project")
    memory_paths.preflight_memory()
    memory_paths.preflight_rules(enabling=action == "enable")
    state, detail = memory_paths.link_state()
    if state not in {"ok", "missing"}:
        raise RuntimeError(f"共用記憶連結衝突:{detail}")
    config_state, config_value = memory_journal.journal_config_state()
    if action in {"enable", "adopt"} and config_state == "other":
        raise RuntimeError(f"remember 的 data_dir 已另外設定為 {config_value}")
    result = MemoryPlan(action, project)
    result.old_journals = old_journals
    result.relevant_values = {"remember_installed": memory_journal.remember_installed()}
    result.relevant_paths = [
        memory_paths.memory_dir(),
        memory_paths.MEMORY_LINK,
        *memory_paths.instruction_paths(),
        memory_paths.source_rules_path(),
        memory_paths.SCRIPT_DIR / "codex" / "AGENTS.md",
        memory_paths.agy_rules_path(),
        memory_paths.legacy_agy_rules_path(),
        memory_paths.codex_override_path(),
        memory_paths.REMEMBER_USER_CONFIG,
    ]
    if action in {"enable", "disable"}:
        result.relevant_paths.append(memory_hooks.settings_path())
    result.relevant_paths.extend(
        memory_paths.rules_target(path) for path in memory_paths.instruction_paths()
    )
    if action == "enable":
        _index_and_link(result)
        _rules(result, enabling=True)
        _ignore_change(result)
        if memory_journal.remember_installed():
            _journal_config(result)
            _settings_change(
                result, memory_hooks.settings_text(enabling=True), enabling=True,
                reason="安裝本機日誌入口 hook，搬移後仍能從專案內查看",
            )
        else:
            result.warnings.append("remember 未安裝；不變更日誌設定，也不安裝外掛。")
            path = memory_hooks.settings_path()
            current = memory_paths._read_text(path) if path.exists() else None
            _settings_change(result, current, enabling=True, reason="")
        result.warnings.append(
            "規則已安裝後，請開新會話驗證；agy CLI 載入仍須實際驗收。"
        )
        if memory_paths.codex_override_path().is_file():
            result.warnings.append("AGENTS.override.md 會遮蔽 Codex 的共用規則。")
        if not memory_paths.source_rules_path().is_file():
            result.warnings.append("資料庫沒有 claude/CLAUDE.md，無法同步該規則來源。")
    elif action == "disable":
        _settings_change(
            result, memory_hooks.settings_text(enabling=False), enabling=False,
            reason="移除 acg 的本機日誌入口 hook，保留其他 hooks",
        )
        _rules(result, enabling=False)
        if state == "ok":
            result.change(
                "unlink",
                memory_paths.MEMORY_LINK,
                "移除共用入口，保留資料",
                target=memory_paths.memory_dir(),
                shared=True,
            )
        _journal_config(result, remove=True)
        result.warnings.append("記憶內容保留；已搬移的日誌不搬回本機。")
    else:
        if action == "adopt":
            if not memory_journal.remember_installed():
                raise RuntimeError("找不到 remember plugin，無法接管日誌")
            _index_and_link(result)
            _journal_config(result)
        _journal(result)
        if action == "adopt":
            _nested_journal(result, requested)
        if project is not None and not memory_paths.project_key(project).stable:
            result.warnings.append("專案鍵值依本機目錄名稱，跨機器一致性未保證。")
    result.relevant_paths = list(dict.fromkeys(result.relevant_paths))
    return result
