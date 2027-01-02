"""status command: diff the staged repo projection against live tool homes."""

import difflib
import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

from .. import herdr, keep_local
from ..claude_plugin import report_plugin_status
from ..console import (
    GREEN,
    NC,
    RED,
    YELLOW,
    log_error,
    log_header,
    log_info,
    log_success,
    log_warn,
)
from ..fsops import dir_has_files, is_excluded
from ..mirrors import check_shared_mirrors
from ..paths import (
    AGY_LEGACY_SKILLS,
    ALL_TOOLS,
    CLAUDE_HOME,
    CLAUDE_MANAGED_DIRS,
    CLAUDE_VENDOR_SKILL_DIRS,
    CODEX_CANONICAL_SKILLS,
    CODEX_LEGACY_SKILLS,
    ENTRYPOINT,
    claude_source_dir,
    codex_live_skills,
    tilde,
    tool_home,
)
from ..plugins import check_plugin_drift
from ..safety import is_reparse_point
from ..skills import (
    legacy_managed_skills,
    managed_skill_orphans,
    unmanaged_skills,
    vendor_skill_candidates,
)
from ..tools import agy, claude, codex
from .apply import _TOOLS

_DIFF_LINES = 20


def _print_diff(ai_file: Path, home_text: str, rel: str) -> None:
    ai_text = ai_file.read_text(encoding="utf-8", errors="replace")
    _print_text_diff(ai_text, home_text, f"ai-config/{rel}", f"live/{rel}")


def _print_text_diff(old: str, new: str, old_label: str, new_label: str) -> None:
    diff_lines = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=old_label, tofile=new_label, lineterm="",
    ))
    for line in diff_lines[:_DIFF_LINES]:
        if line.startswith("-"):
            print(f"{RED}{line}{NC}")
        elif line.startswith("+"):
            print(f"{GREEN}{line}{NC}")
        else:
            print(line)
    if len(diff_lines) > _DIFF_LINES:
        # 截斷要說出來,不然看的人會以為後面沒有差異
        print(f"  … 還有 {len(diff_lines) - _DIFF_LINES} 行差異沒有列出")


def _print_settings_diff(repo: object, live: object, rel: str, *, claude_hooks: bool) -> None:
    """Only what differs in value: key order changes whenever a tool rewrites the file."""
    def dump(value: object) -> str:
        value = _hooks_unordered(value) if claude_hooks else value
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)

    _print_text_diff(dump(repo), dump(live), f"ai-config/{rel}", f"live/{rel}")


def _report_rerender(merge, ai_file: Path, live_text: str, rel: str, *, claude_hooks: bool) -> bool:
    """Same shared content, but apply would still rewrite the file.

    The repository can stay at one commit while acg changes how it writes
    a file from it (a portable path resolved per machine, a new hook
    format); comparing shared content alone calls that already applied.
    """
    from ..shared_hooks import DefinitionError

    # hook 列順序不算差異只對 Claude Code 成立(同一事件的 hook 並行跑)
    normalize = _hooks_unordered if claude_hooks else (lambda value: value)
    ai_text = ai_file.read_text(encoding="utf-8-sig", errors="replace")
    try:
        rendered = merge(ai_text, live_text)
        # 只差格式不算:手改過排版的設定檔不該一直被報有差異
        if normalize(json.loads(rendered)) == normalize(json.loads(live_text.lstrip("\ufeff"))):
            return False
    except DefinitionError as error:
        log_warn(f"{rel}:共用 hook 定義有誤,apply 會失敗:{error}")
        return True
    except json.JSONDecodeError:
        return False
    print(f"  {YELLOW}~ {rel}{NC} (this acg writes it differently; apply updates it)")
    def dump(text: str) -> str:
        value = normalize(json.loads(text.lstrip("\ufeff")))
        return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)

    _print_text_diff(dump(live_text), dump(rendered), f"live/{rel}", f"apply/{rel}")
    return True


def _hooks_unordered(document: object) -> object:
    """The settings with each event's hook rows in a fixed order.

    Claude Code runs every matching hook of an event in parallel, so the
    order of the rows means nothing; apply and the handoff reminder each
    append their own rows and leave them in a different order.
    """
    if not isinstance(document, dict) or not isinstance(document.get("hooks"), dict):
        return document
    events = {
        event: sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False))
        if isinstance(rows, list) else rows
        for event, rows in document["hooks"].items()
    }
    return {**document, "hooks": events}


def _report_shared_hook_projection(tool: str) -> bool:
    if tool not in ("codex", "agy"):
        return False
    from .. import shared_hooks

    try:
        pending = shared_hooks.pending_projection(tool)
    except (OSError, RuntimeError, ValueError) as error:
        # 沒比對成就不能說一致
        log_warn(f"共用 hook 無法比對:{error}")
        return True
    for path in pending:
        print(f"  {YELLOW}~ {path}{NC} (shared hooks; apply updates it)")
    return bool(pending)


def _latest_mtime_ns(path: Path) -> "int | None":
    try:
        latest = path.stat().st_mtime_ns
    except OSError:
        return None
    if not path.is_dir() or is_reparse_point(path):
        return latest
    for child in path.rglob("*"):
        if is_reparse_point(child):
            continue
        try:
            latest = max(latest, child.stat().st_mtime_ns)
        except OSError:
            continue
    return latest


def _format_mtime(value: "int | None") -> str:
    if value is None:
        return "unknown"
    timestamp = value / 1_000_000_000
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def _print_mtime_hint(repo_path: Path, live_path: Path) -> None:
    repo_mtime = _latest_mtime_ns(repo_path)
    live_mtime = _latest_mtime_ns(live_path)
    if repo_mtime is None or live_mtime is None:
        newer = "unknown"
    elif abs(repo_mtime - live_mtime) <= 1_000_000_000:
        newer = "timestamps effectively equal"
    elif repo_mtime > live_mtime:
        newer = "repo newer"
    else:
        newer = "live newer"
    print(
        f"    mtime hint: {newer}; repo {_format_mtime(repo_mtime)}; "
        f"live {_format_mtime(live_mtime)}"
    )


def _mirror_live_only_files(stage_dir: Path, live_dir: Path) -> list[Path]:
    if not live_dir.is_dir():
        return []
    # A managed directory the repo does not track yet still has live content to
    # report — treat a missing stage side as empty rather than skipping the tree.
    staged = (
        {
            path.relative_to(stage_dir)
            for path in stage_dir.rglob("*")
            if path.is_file()
        }
        if stage_dir.is_dir()
        else set()
    )
    removals = []
    for path in live_dir.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(live_dir)
        if any(is_excluded(part) for part in relative.parts):
            continue
        # Claude Code 自己維護的第一方技能快取:不收進 repo,也不該說要刪
        if any(part in CLAUDE_VENDOR_SKILL_DIRS for part in relative.parts):
            continue
        if relative not in staged:
            removals.append(relative)
    return sorted(removals)


def _report_synced_from_account(stage_dir: Path) -> None:
    left_out = claude.skills_left_out(stage_dir)
    if left_out:
        log_info(
            f"claude.ai 已同步,Claude 不另裝本機版(Codex/agy 照裝): {', '.join(left_out)}"
        )


def _planned_removals(tool: str, stage_dir: Path, home_dir: Path) -> list[Path]:
    removals = []
    if tool == "claude":
        exact_mirrors = CLAUDE_MANAGED_DIRS
    elif tool == "agy":
        exact_mirrors = ["plugins"]
    else:
        exact_mirrors = []
    for name in exact_mirrors:
        # agy mirrors plugins/ only when the repo has it, leaving the live tree
        # alone otherwise, so reporting it as pending deletion would contradict
        # apply. Claude instead deletes a managed directory the repo dropped,
        # so there the live-only files really are going away.
        if (tool == "agy" or keep_local.is_soft()) and not (stage_dir / name).is_dir():
            continue
        removals.extend(
            Path(name) / relative
            for relative in _mirror_live_only_files(
                stage_dir / name, home_dir / name
            )
        )

    if tool in ("codex", "agy"):
        staged_skills = stage_dir / "skills"
        live_skills = (
            codex_live_skills() if tool == "codex" else home_dir / "skills"
        )
        if staged_skills.is_dir():
            for skill in staged_skills.iterdir():
                if not skill.is_dir() or skill.name.startswith("."):
                    continue
                removals.extend(
                    Path("skills") / skill.name / relative
                    for relative in _mirror_live_only_files(
                        skill, live_skills / skill.name
                    )
                )
        removals.extend(
            Path("skills") / name
            for name in managed_skill_orphans(staged_skills, live_skills)
        )
    return sorted(set(removals))


_GROUP_THRESHOLD = 3
# 超過這個數量就不再一行一個路徑,改印成一行名稱清單
_UNMANAGED_LIST_THRESHOLD = 5


def _group_key(path: str) -> str:
    """聚合鍵:skills/acg/** → skills/acg,commands/x.md → commands。"""
    parts = path.split("/")
    if len(parts) == 1:
        return path
    if len(parts) == 2:
        return parts[0]
    return f"{parts[0]}/{parts[1]}"


def _print_new_files(entries: "list[tuple[str, Path]]") -> None:
    # 一行一檔在首次同步會列出數百行;同目錄超過門檻就收成統計行
    groups: dict[str, list[tuple[str, Path]]] = {}
    for rel_text, ai_file in entries:
        groups.setdefault(_group_key(rel_text), []).append((rel_text, ai_file))
    for key in sorted(groups):
        members = groups[key]
        if len(members) > _GROUP_THRESHOLD:
            latest = max((_latest_mtime_ns(f) or 0) for _, f in members)
            print(
                f"  {GREEN}+ {key}/{NC} ({len(members)} files only in "
                f"ai-config; repo modified {_format_mtime(latest or None)})"
            )
        else:
            for rel_text, ai_file in members:
                print(
                    f"  {GREEN}+ {rel_text}{NC} (only in ai-config; "
                    f"repo modified {_format_mtime(_latest_mtime_ns(ai_file))})"
                )


def _print_removal_entries(removals: "list[Path]", home_dir: Path) -> None:
    groups: dict[str, list[Path]] = {}
    for relative in removals:
        groups.setdefault(_group_key(relative.as_posix()), []).append(relative)
    for key in sorted(groups):
        members = groups[key]
        if len(members) > _GROUP_THRESHOLD:
            print(
                f"  {RED}- {key}/{NC} ({len(members)} files only in live; "
                "apply removes)"
            )
        else:
            for relative in members:
                live_path = home_dir / relative
                print(
                    f"  {RED}- {relative.as_posix()}{NC} "
                    "(only in live; apply removes; "
                    f"live modified {_format_mtime(_latest_mtime_ns(live_path))})"
                )


def _codex_model_notices() -> None:
    from ..remember_hosts import codex_config, codex_homes

    seen = set()
    for home in codex_homes():
        config = home / "config.toml"
        try:
            stat = config.stat()
            key = (stat.st_dev, stat.st_ino)
            if key in seen:
                continue
            current = codex_config(home).get("model")
            if not isinstance(current, str) or not current.strip():
                continue
            cache = json.loads((home / "models_cache.json").read_text(encoding="utf-8"))
        except (OSError, RuntimeError, ValueError):
            continue
        models = cache.get("models") if isinstance(cache, dict) else None
        if not isinstance(models, list):
            continue
        listed = [m for m in models if isinstance(m, dict) and m.get("visibility") == "list"
                  and isinstance(m.get("slug"), str) and m["slug"].strip()
                  and type(m.get("priority")) is int]
        if listed:
            first = min(listed, key=lambda m: m["priority"])["slug"]
            if first != current and first.isprintable() and current.isprintable():
                log_info(f"{home.name} 這台用 {current}，清單排第一的是 {first}。要換在 Codex 用 /model")
                seen.add(key)


def _report_agy_rules() -> bool:
    from .. import memory_paths

    if not memory_paths.agy_present():
        return False
    try:
        if warning := memory_paths.agy_size_warning():
            log_warn(warning)
        if not (memory_paths.live_rules_path().is_file() or memory_paths.source_rules_path().is_file()):
            return False
        if not memory_paths.live_rules_path().is_file():
            log_info("還沒有 ~/.claude/CLAUDE.md，agy 引入的全域規則是空的；先執行 apply claude")
        if memory_paths.agy_rules_current():
            if not (memory_paths.live_memory_enabled() and memory_paths.legacy_agy_change()):
                return False
            log_warn("- ~/.gemini/config/rules/acg-memory.md 的舊記憶區塊 (apply 會移除)")
            return True
        label = memory_paths.AGY_RULES_LABEL
        if memory_paths.agy_rules_path().exists():
            log_warn(f"~ {label} (不同)")
            memory_paths.preflight_agy_rules()
        else:
            log_warn(f"+ {label} (缺少)")
    except (OSError, RuntimeError) as exc:
        log_warn(str(exc))
    return True


def status_tool(tool: str) -> None:
    module = _TOOLS[tool]
    home_dir = tool_home(tool)
    stage_dir = Path(tempfile.mkdtemp())
    try:
        module.stage_projection(stage_dir)
        log_header(f"Status: {tool}")
        has_diff = tool == "agy" and _report_agy_rules()
        if keep_local.is_soft() and dir_has_files(stage_dir) and tool_home(tool).is_dir():
            try:
                keep_local.report(tool, *keep_local.fold(tool, stage_dir))
            except (OSError, ValueError) as exc:
                log_warn(f"算不出這台要保留哪些,下面照 hard 比;apply 會停下來不動:{exc}")
        if tool == "codex":
            _codex_model_notices()
        if tool == "claude":
            _report_synced_from_account(stage_dir)

        if not dir_has_files(stage_dir):
            log_warn(f"No config in ai-config/{tool}/")
            _report_shared_hook_projection(tool)
            return
        if not home_dir.is_dir() and not (
            tool == "codex" and codex_live_skills().is_dir()
        ):
            log_warn(f"Tool home directory not found: {home_dir}")
            return

        new_files: list[tuple[str, Path]] = []
        for ai_file in sorted(p for p in stage_dir.rglob("*") if p.is_file()):
            rel = ai_file.relative_to(stage_dir)
            if is_excluded(rel):
                continue
            rel_text = rel.as_posix()
            if tool == "codex" and rel.parts[0] == "skills":
                home_file = CODEX_CANONICAL_SKILLS.joinpath(*rel.parts[1:])
                if not CODEX_CANONICAL_SKILLS.exists():
                    home_file = codex_live_skills().joinpath(*rel.parts[1:])
            else:
                home_file = home_dir / rel

            if not home_file.is_file():
                new_files.append((rel_text, ai_file))
                has_diff = True
                continue

            ai_bytes = ai_file.read_bytes()
            home_bytes = home_file.read_bytes()
            # settings.json 一字不差也可能被這版 acg 寫成別的樣子,要往下比
            rendered = tool in ("claude", "agy") and rel_text == "settings.json"
            if ai_bytes == home_bytes and not rendered:
                continue

            if tool == "codex" and rel_text == "config.toml":
                repo_text = ai_bytes.decode("utf-8", errors="replace")
                declared = codex.declared_marketplaces(repo_text)
                repo_config = codex.filter_codex_config(repo_text, declared=declared)
                filtered = codex.filter_codex_config(
                    home_bytes.decode("utf-8", errors="replace"), declared=declared,
                )
                if repo_config == filtered:
                    continue
                print(
                    f"  {YELLOW}~ {rel_text}{NC} "
                    "(differs, general settings only)"
                )
                _print_diff(ai_file, filtered, rel_text)
                _print_mtime_hint(ai_file, home_file)
                has_diff = True
            elif tool == "claude" and rel_text == "settings.json":
                repo_settings = claude.shared_claude_settings(
                    ai_bytes.decode("utf-8-sig", errors="replace")
                )
                live_text = home_bytes.decode("utf-8-sig", errors="replace")
                live_settings = claude.shared_claude_settings(live_text)
                if repo_settings == live_settings:
                    has_diff |= _report_rerender(
                        claude.merge_claude_settings, ai_file, live_text, rel_text,
                        claude_hooks=True,
                    )
                    continue
                print(
                    f"  {YELLOW}~ {rel_text}{NC} "
                    "(differs, shared settings only)"
                )
                _print_settings_diff(repo_settings, live_settings, rel_text, claude_hooks=True)
                _print_mtime_hint(ai_file, home_file)
                has_diff = True
            elif tool == "agy" and rel_text == "settings.json":
                repo_settings = agy.shared_agy_settings(
                    ai_bytes.decode("utf-8-sig", errors="replace")
                )
                live_text = home_bytes.decode("utf-8-sig", errors="replace")
                live_settings = agy.shared_agy_settings(live_text)
                if repo_settings == live_settings:
                    has_diff |= _report_rerender(
                        agy.merge_agy_settings, ai_file, live_text, rel_text,
                        claude_hooks=False,
                    )
                    continue
                print(
                    f"  {YELLOW}~ {rel_text}{NC} "
                    "(differs, shared settings only)"
                )
                _print_settings_diff(repo_settings, live_settings, rel_text, claude_hooks=False)
                _print_mtime_hint(ai_file, home_file)
                has_diff = True
            else:
                print(f"  {YELLOW}~ {rel_text}{NC}")
                _print_diff(
                    ai_file,
                    home_bytes.decode("utf-8", errors="replace"),
                    rel_text,
                )
                _print_mtime_hint(ai_file, home_file)
                has_diff = True

        _print_new_files(new_files)

        removals = _planned_removals(tool, stage_dir, home_dir)
        if removals:
            _print_removal_entries(removals, home_dir)
            has_diff = True

        has_diff |= _report_shared_hook_projection(tool)

        if has_diff:
            log_info(
                "mtime is a hint only; Git checkout and copy operations can change it"
            )
        else:
            log_success("No differences found")
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

def _skill_stores(tool: str) -> list[tuple[str, Path]]:
    """Live skill directories to inspect, as (label, path) per selected tool."""
    stores: list[tuple[str, Path]] = []
    for selected_tool in ALL_TOOLS:
        if tool not in ("all", selected_tool):
            continue
        if selected_tool == "claude":
            stores.append(("claude", CLAUDE_HOME / "skills"))
        elif selected_tool == "codex":
            stores.append(("codex", codex_live_skills()))
        else:
            stores.append((selected_tool, tool_home(selected_tool) / "skills"))
    return stores


def check_env_paths(tool: str) -> None:
    """Warn about env values naming a path that does not exist here.

    env is machine-local and no longer synced, but a value that travelled
    before that rule stays behind on every machine it reached. A Linux
    CODEX_HOME on a Windows box makes its CLI warn on every run, and
    nothing ever revisits it.
    """
    if tool not in ("all", "claude"):
        return
    path = CLAUDE_HOME / "settings.json"
    if not path.is_file():
        return
    try:
        values = json.loads(path.read_text(encoding="utf-8-sig")).get("env", {})
    except (OSError, ValueError):
        return
    if not isinstance(values, dict):
        return
    missing = [
        f"{key}={value}"
        for key, value in values.items()
        if isinstance(value, str)
        # 只看長得像絕對路徑的值;PATH 那種多段的不在此列
        and value.startswith(("/", "~")) and os.pathsep not in value
        and not Path(value).expanduser().exists()
    ]
    if not missing:
        return
    log_warn(f"claude: settings.json 的 env 有 {len(missing)} 個值指向不存在的路徑")
    for item in missing:
        print(f"    {item}")
    log_info("這類值常是從別台同步過來的殘留;env 不再同步,要自己刪掉")


def _shown_dir(path: Path) -> str:
    # tilde() 在 Windows 給反斜線;後面再接 / 就成了 ~\.claude\skills/
    return tilde(path).replace("\\", "/") + "/"


def check_vendor_skill_candidates(tool: str) -> bool:
    """Name live skill directories the repository does not know about.

    Claude's store has no manifest, so unmanaged_skills is blind there.
    Without this, the next tool that writes its own cache under skills/
    is discovered the way skills/synced/ was: by apply deleting it.
    """
    if tool not in ("all", "claude"):
        return False
    names = vendor_skill_candidates(
        CLAUDE_HOME / "skills",
        claude_source_dir() / "skills",
        CLAUDE_VENDOR_SKILL_DIRS,
    )
    if not names:
        return False
    log_warn(f"claude: {len(names)} skill 目錄只在 live,資料庫沒有")
    print(f"    {_shown_dir(CLAUDE_HOME / 'skills')}")
    print(f"    {', '.join(names)}")
    if keep_local.is_soft():
        log_info("這台是 soft,apply 會留著;但 push claude 會把它們收進資料庫,傳給所有電腦")
        return True
    log_info(
        "手動安裝的技能會被 apply 刪掉;若是某個工具自己維護的快取,"
        "要加進 CLAUDE_VENDOR_SKILL_DIRS 排除"
    )
    return True


def check_unmanaged_skills(tool: str) -> bool:
    found = False
    for label, store in _skill_stores(tool):
        names = unmanaged_skills(store)
        if not names:
            continue
        found = True
        log_warn(
            f"{label}: {len(names)} skill(s) on disk that ai-config does not manage"
        )
        print(f"    {_shown_dir(store)}")
        # 一行一個路徑會刷掉整個畫面(某些機器有數十個工具自帶的技能),
        # 超過門檻就併成一行名稱清單
        if len(names) > _UNMANAGED_LIST_THRESHOLD:
            print(f"    {', '.join(names)}")
        else:
            for name in names:
                print(f"    {name}")
    if found:
        log_info("These are left untouched by apply; remove any you no longer want")
        log_info(
            f"工具自帶的技能可以標記為已知,不再列出:{ENTRYPOINT} ignore-skills [tool]"
        )
    return found


def check_legacy_skills(tool: str) -> bool:
    """Old copies acg wrote before the skills folder moved; the tool loads both."""
    found = False
    for label, legacy in (("codex", CODEX_LEGACY_SKILLS), ("agy", AGY_LEGACY_SKILLS)):
        if tool not in ("all", label):
            continue
        names = legacy_managed_skills(legacy)
        if not names:
            continue
        found = True
        log_warn(f"{label}: {len(names)} old skill copies acg wrote before the folder moved")
        print(f"    {_shown_dir(legacy)}")
        print(f"    {', '.join(names)}")
    if found:
        log_info(f"The tool loads these next to the current ones; {ENTRYPOINT} apply backs them up and removes them")
    return found


def check_skills_on_disk(tool: str) -> None:
    """Every check, then one verdict: each used to print its own, and they contradicted."""
    found = check_unmanaged_skills(tool)
    found = check_vendor_skill_candidates(tool) or found
    found = check_legacy_skills(tool) or found
    if not found:
        log_success("No unmanaged skill directories")


def run_ignore_skills(tool: str) -> int:
    """Mark the tool's current unmanaged skills as known, once.

    A snapshot, not a curated list: nothing here needs maintaining when a
    tool changes what it ships. Anything added later is reported once so
    the choice is made again, deliberately.
    """
    from ..skills import acknowledge_unmanaged

    log_header("Ignore tool-provided skills")
    if tool not in (*ALL_TOOLS, "all"):
        log_error(f"Unknown tool: {tool}")
        return 1

    total = 0
    for label, store in _skill_stores(tool):
        names = acknowledge_unmanaged(store)
        if not names:
            continue
        total += len(names)
        log_success(f"{label}: 已記住 {len(names)} 個工具自帶技能")
    if total == 0:
        log_info("沒有未管理的技能需要標記")
        return 0
    log_info("這些技能不會再出現在 status;工具日後新增的仍會提醒一次")
    return 0


def _status_herdr() -> bool:
    try:
        live = herdr.discover()
        if live is None:
            return True
        repo_config, repo_manifest = herdr.repo_files()
        saved_config = herdr.read_config(repo_config)
        live_config = herdr.read_config(live.config)
        saved = herdr.read_manifest(repo_manifest)
        installed = herdr.read_registry(live.registry)
        integrations = herdr.integration_statuses(live)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        log_error(f"Could not compare Herdr settings: {exc}")
        return False

    # The default installation may have neither config nor plugins yet.
    if (
        saved_config is None and live_config is None
        and not (repo_manifest.is_file() or live.registry.is_file())
        and not integrations
    ):
        return True
    log_header("Status: herdr")
    if saved_config != live_config:
        if saved_config is None:
            log_info("config.toml: only on this machine")
        elif live_config is None:
            log_info("config.toml: only in ai-config")
        else:
            print(f"  {YELLOW}~ config.toml{NC}")
            _print_text_diff(
                saved_config.decode("utf-8", errors="replace"),
                live_config.decode("utf-8", errors="replace"),
                "ai-config/herdr/config.toml", "live/herdr/config.toml",
            )
            _print_mtime_hint(repo_config, live.config)

    unsupported = {name for name, plugin in saved.items() if not plugin.supports_current_os()}
    for name in sorted(unsupported):
        log_info(f"Herdr plugin {name}: skipped on this platform")
    applicable = {name: plugin for name, plugin in saved.items() if name not in unsupported}
    manifest = {name: plugin for name, plugin in installed.items()
                if plugin is not None and name not in unsupported}
    if applicable != manifest:
        print(f"  {YELLOW}~ plugins.json{NC}")
        _print_text_diff(
            herdr.manifest_text(applicable), herdr.manifest_text(manifest),
            "ai-config/herdr/plugins.json", "live/herdr/plugins.json",
        )
    local_only = sorted(installed.keys() - saved.keys())
    for name in local_only:
        log_info(f"Herdr plugin {name}: only on this machine")
    for item in integrations:
        ver = f" ({item.version})" if item.version else ""
        if item.state == "current":
            log_success(f"Herdr integration {item.label}: current{ver}")
        elif item.state == "outdated":
            print(f"  {YELLOW}~ integration {item.label}{NC}: outdated{ver} (apply updates it)")
        else:
            print(f"  {YELLOW}+ integration {item.label}{NC}: not installed (apply installs it)")
    pending_integrations = any(item.needs_install for item in integrations)
    if saved_config == live_config and applicable == manifest and not local_only and not pending_integrations:
        log_success("No differences found")
    return True


def show_status(tool: str, *, category: str = "all") -> bool:
    if category == "herdr":
        return _status_herdr()
    for selected_tool in ALL_TOOLS:
        if tool in ("all", selected_tool):
            status_tool(selected_tool)
    herdr_ok = tool != "all" or _status_herdr()
    log_header("Shared skill mirrors")
    check_shared_mirrors()
    log_header("Unmanaged skills")
    check_skills_on_disk(tool)
    check_env_paths(tool)
    log_header("Plugin drift")
    check_plugin_drift()
    log_header("Plugin versions")
    report_plugin_status(tool)
    return herdr_ok
