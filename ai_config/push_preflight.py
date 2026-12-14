"""Push checks that run before anything is staged or shown.

Scope, working tree, upstream position, credential files and credential
content: everything that decides whether a push may go ahead at all.
"""

import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import herdr, note_merge, push_review
from .commands.apply import _selected_tools
from .commands.sync import (
    _git_failure,
    _hint_remote_access,
    _repository_operation,
    _run_repo_git,
    fast_forward_to_upstream,
)
from .config import configured_remote_provider
from .console import log_error, log_info, log_warn
from .memory_paths import INDEX_NAME
from .paths import (
    ENTRYPOINT,
    EXCLUDED_FILES,
    MEMORY_DIR_NAME,
    SCRIPT_DIR,
    WINDOWS_MODE,
)
from .safety import SECRET_PATTERN as _SECRET_PATTERN
from .safety import carries_unreviewed_secret, is_reparse_point, reviewed_keys

_ALLOW_SECRET_PATHS = False
# 看過、確定是誤判的那幾份:只放行它們,同一次推送裡其他被判定的照樣處理
_ALLOWED_SECRET_PATHS: dict[str, frozenset[bytes]] = {}
# 這次推送實際送出的 commit:放行記錄只從這一版讀，別的 clone 之後推的版本沒人看過
_PUSHED_SHA = ""


@dataclass(frozen=True)
class _PushSnapshot:
    branch: str
    head: str
    upstream_remote: str
    upstream_ref: str
    upstream_commit: str


@dataclass(frozen=True)
class _PushPreflight:
    ahead: int
    has_changes: bool


# 記憶不是工具,但在 push 裡是一個可選範圍:memory/ 是資料 repo 的普通追蹤目錄
MEMORY_SCOPE = MEMORY_DIR_NAME


def _push_scopes(tool: str) -> list[str]:
    if tool == MEMORY_SCOPE:
        return [MEMORY_SCOPE]
    scopes = _selected_tools(tool)
    if tool == "all":
        scopes.extend(("herdr", MEMORY_SCOPE))
    return scopes


def _only_memory_changes() -> bool:
    working = _working_paths()
    return bool(working) and all(
        path.startswith(f"{MEMORY_SCOPE}/") for path in working
    )


def _changed_scopes(selected: list[str], paths: list[str]) -> list[str]:
    return [
        scope
        for scope in selected
        if any(path == scope or path.startswith(f"{scope}/") for path in paths)
    ]


def _memory_root_available(selected: list[str], paths: list[str]) -> bool:
    if (
        MEMORY_SCOPE in _changed_scopes(selected, paths)
        and not (SCRIPT_DIR / MEMORY_DIR_NAME).is_dir()
    ):
        log_error(
            "Memory directory is missing or is not a directory; push cancelled."
        )
        log_info("Restore memory/ before pushing; a missing root is not a deletion request")
        return False
    return True


def _push_preflight(
    selected: list[str], _caught_up: bool = False,
) -> "_PushPreflight | None":
    operation = _repository_operation()
    if operation is not None:
        if operation != "<invalid>":
            log_error(
                f"Data repository has a {operation} in progress; push cancelled."
            )
        return None
    # 上次同步被打斷而暫存在 .git 裡的筆記,先放回工作區才看得到、推得上去
    note_merge.recover(SCRIPT_DIR)

    status = _run_repo_git("status", "--porcelain=v1", "--untracked-files=all")
    if status.returncode != 0:
        _git_failure("Reading repository status", status)
        return None
    has_changes = bool(status.stdout.strip())
    if has_changes:
        staged = _staged_paths()
        if staged is None:
            return None
        if staged:
            log_error("Data repository has pre-staged changes; push cancelled:")
            push_review._print_capped(staged)
            log_info(
                "Unstage them before retrying so push can review the full diff "
                "(a push that crashed or was killed while asking can leave them)"
            )
            return None

        working = _working_paths()
        if working is None:
            return None
        if not _memory_root_available(selected, working):
            return None
        outside = _paths_outside(working, selected)
        held = _held_notes(outside) if MEMORY_SCOPE not in selected else set()
        if held:
            # memory push 本來就會把它們留在本機;拿它們擋工具的推送,兩邊就互相卡死:
            # push codex 叫人先推記憶,記憶推送又把它們留下(2026-10-27)
            log_info(f"{len(held)} 則疑似含憑證的筆記留在本機,記憶推送也不會帶上;不擋這次推送")
            outside = [path for path in outside if path not in held]
        if outside and MEMORY_SCOPE not in selected and all(
            path.startswith(f"{MEMORY_SCOPE}/") for path in outside
        ):
            # 記憶一直在變(remember 外掛、日誌),由 memory push 和排程負責;拿它擋
            # push claude,agent 就得先推記憶、再被記憶的確認卡住(2026-11-13 一台 Windows)
            log_info(f"記憶有 {len(outside)} 個未提交的改動,留給 memory push,這次不動它")
            outside = []
        if outside and selected == [MEMORY_SCOPE]:
            # 記憶是自己一個範圍,而且多半由排程推。設定目錄有什麼改動與它無關,
            # 拿那些擋下來只會讓沒人看著的排程整晚不跑 — 昨晚就是這樣失敗的。
            # 其他範圍仍然要擋:那是人在選,漏掉一塊值得提醒。
            log_info(f"這次只推 {MEMORY_SCOPE},其他 {len(outside)} 個未提交的改動不動它")
            outside = []
        if outside:
            log_error("Uncommitted paths outside the selected tools; push cancelled:")
            push_review._print_capped(outside)
            if all(path.startswith(f"{MEMORY_SCOPE}/") for path in outside):
                log_info(
                    f"Run {ENTRYPOINT} memory push first, or {ENTRYPOINT} push all"
                )
            elif MEMORY_SCOPE not in selected:
                log_info(
                    f"Run {ENTRYPOINT} push all if every listed path is intentional"
                )
            return None

        credentials = _credential_paths(working)
        if credentials:
            log_error("Uncommitted credential files detected; push cancelled:")
            for path in credentials:
                print(f"  {path}")
            return None

    branch = _run_repo_git("symbolic-ref", "--quiet", "--short", "HEAD")
    if branch.returncode != 0:
        log_error("Data repository is in detached HEAD state; push cancelled.")
        return None

    if configured_remote_provider() == "gdrive":
        from .gdrive_client import GDriveClient

        if branch.stdout.strip() != "main":
            log_error("Google Drive data repository must use the main branch.")
            return None

        client = GDriveClient()
        head_info = client.get_head_info()

        local_head_result = _run_repo_git("rev-parse", "--verify", "HEAD")
        local_head = (
            local_head_result.stdout.strip()
            if local_head_result.returncode == 0
            else ""
        )
        ahead = 0
        if head_info and "commit" in head_info:
            if not local_head:
                log_error(
                    "Google Drive contains repository history but the local "
                    "repository has no commits; pull first."
                )
                return None
            remote_commit = head_info["commit"]
            if remote_commit != local_head:
                ancestor_check = _run_repo_git(
                    "merge-base",
                    "--is-ancestor",
                    remote_commit,
                    local_head,
                )
                if ancestor_check.returncode != 0:
                    log_error(
                        "Data repository is not synchronized with Google Drive "
                        "(diverged); push cancelled."
                    )
                    log_info(f"Run {ENTRYPOINT} pull before pushing local configuration")
                    return None

                ahead_count = _run_repo_git(
                    "rev-list",
                    "--count",
                    f"{remote_commit}..{local_head}",
                )
                if ahead_count.returncode == 0:
                    try:
                        ahead = int(ahead_count.stdout.strip())
                    except ValueError:
                        ahead = 0
        elif local_head:
            ahead_count = _run_repo_git("rev-list", "--count", local_head)
            if ahead_count.returncode != 0:
                _git_failure("Counting unpublished local commits", ahead_count)
                return None
            try:
                ahead = int(ahead_count.stdout.strip())
            except ValueError:
                log_error("Could not count unpublished local commits.")
                return None

        if ahead and has_changes:
            log_error(
                "Data repository has both uncommitted changes and unpublished "
                "local commits; push cancelled."
            )
            log_info("Publish or resolve the existing commits before retrying")
            return None
        return _PushPreflight(ahead=ahead, has_changes=has_changes)

    fetch = _run_repo_git("fetch", "--quiet")
    if fetch.returncode != 0:
        _git_failure("Fetching repository updates", fetch)
        _hint_remote_access(fetch)
        return None

    upstream = _run_repo_git(
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{upstream}",
    )
    if upstream.returncode != 0:
        log_error("Current data repository branch has no upstream; push cancelled.")
        return None

    counts = _run_repo_git(
        "rev-list",
        "--left-right",
        "--count",
        "HEAD...@{upstream}",
    )
    if counts.returncode != 0:
        _git_failure("Comparing the local branch with its upstream", counts)
        return None
    try:
        ahead, behind = (int(value) for value in counts.stdout.split())
    except ValueError:
        log_error("Could not determine whether the data repository is synchronized.")
        return None
    target = _upstream_commit() if behind and not ahead and selected == [MEMORY_SCOPE] else None
    if target and not _caught_up and _incoming_only_memory(target):
        # 筆記不經 apply,其他機器推了 commit 就讓這台先跟上;以前每次都要人先 pull
        # 再推(2026-12-10 一則被放行的筆記推了四次)。兩邊都改過的筆記在快轉時合併
        log_info(f"Data repository is {behind} behind its upstream; catching up before the memory push")
        if not fast_forward_to_upstream(behind, target):
            log_info(f"Resolve it with {ENTRYPOINT} pull, then push again")
            return None
        # 快轉可能把未追蹤的同內容檔挪走,工作區要重新看一次
        return _push_preflight(selected, _caught_up=True)
    if behind:
        log_error(
            "Data repository is not synchronized with its upstream "
            f"(ahead {ahead}, behind {behind}); push cancelled."
        )
        if ahead:
            log_info("Resolve the diverged branch manually before pushing")
        else:
            log_info(f"Run {ENTRYPOINT} pull before pushing local configuration")
        return None
    if ahead and has_changes:
        log_error(
            "Data repository has both uncommitted changes and unpublished "
            "local commits; push cancelled."
        )
        log_info("Publish or resolve the existing commits before retrying")
        return None
    return _PushPreflight(ahead=ahead, has_changes=has_changes)


def _upstream_commit() -> "str | None":
    resolved = _run_repo_git("rev-parse", "--verify", "@{upstream}")
    return resolved.stdout.strip() or None if resolved.returncode == 0 else None


def _incoming_only_memory(target: str) -> bool:
    """Whether the commits waiting upstream change nothing outside the notebook.

    A memory push catches up by itself only then: catching up on a tool's
    settings moves the repository past what this machine has applied, which
    is `pull`'s to do with someone watching.
    """
    # 判斷跟快轉用同一個 commit:中間有人 fetch,@{upstream} 可能已經帶進工具設定
    incoming = _run_repo_git("diff", "-z", "--name-only", "--no-renames", "HEAD", target)
    if incoming.returncode != 0:
        return False
    return all(
        path.startswith(f"{MEMORY_SCOPE}/") for path in incoming.stdout.split("\0") if path
    )


def _paths_outside(paths: list[str], selected: list[str]) -> list[str]:
    prefixes = tuple(f"{tool}/" for tool in selected if tool != "herdr")
    herdr_files = {f"herdr/{herdr.CONFIG}", f"herdr/{herdr.MANIFEST}"} if "herdr" in selected else set()
    return [
        path
        for path in paths
        if (relative := path.replace("\\", "/")) not in herdr_files
        and not relative.startswith(prefixes)
    ]


def _credential_paths(paths: list[str]) -> list[str]:
    return [
        relative
        for relative in paths
        if any(
            part in EXCLUDED_FILES
            for part in relative.replace("\\", "/").split("/")
        )
    ]


def _staged_credentials() -> list[str]:
    paths = _staged_paths()
    if paths is None:
        return ["<scan failed>"]
    return _credential_paths(paths)


def _staged_paths(*, diff_filter: "str | None" = None) -> "list[str] | None":
    args = ["diff", "--cached", "--name-only", "-z"]
    if diff_filter is not None:
        args.append(f"--diff-filter={diff_filter}")
    result = _run_repo_git(*args)
    if result.returncode != 0:
        _git_failure("Scanning staged paths", result)
        return None
    return [relative for relative in result.stdout.split("\0") if relative]


def _staged_status() -> "list[str] | None":
    """What will be committed, one ``git status`` style line per path.

    Read from the index after staging, so a note left out of a memory push
    is not listed, and from ``-z`` output, so a non-ASCII name is not quoted.
    """
    result = _run_repo_git("diff", "--cached", "--name-status", "-z")
    if result.returncode != 0:
        _git_failure("Scanning staged paths", result)
        return None
    lines = []
    fields = iter(result.stdout.split("\0"))
    for status in fields:
        if not status:
            continue
        path = _shown_path(next(fields, ""))
        if status[0] in "RC":
            path = f"{path} -> {_shown_path(next(fields, ''))}"
        lines.append(f"{status[0]}  {path}")
    return lines


def _shown_path(path: str) -> str:
    # -z 不跳脫任何字元;檔名裡的換行或終端控制碼會偽造確認清單
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in path
    )


def _working_paths() -> "list[str] | None":
    head = _run_repo_git("rev-parse", "--verify", "--quiet", "HEAD")
    if head.returncode == 0:
        tracked_runs = [_run_repo_git("diff", "--name-only", "-z", "HEAD", "--")]
    else:
        # 全新 repo 的 unborn HEAD 沒有比較基準(gdrive 首次 push 會遇到):
        # 改以「索引 vs 空樹」(--cached)加「工作樹 vs 索引」涵蓋所有未提交內容。
        tracked_runs = [
            _run_repo_git("diff", "--cached", "--name-only", "-z", "--"),
            _run_repo_git("diff", "--name-only", "-z", "--"),
        ]
    untracked = _run_repo_git(
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
    )
    checks = [("Scanning uncommitted paths", run) for run in tracked_runs]
    checks.append(("Scanning untracked paths", untracked))
    for action, result in checks:
        if result.returncode != 0:
            _git_failure(action, result)
            return None
    paths: set[str] = set()
    for run in tracked_runs:
        paths.update(run.stdout.split("\0"))
    paths.update(untracked.stdout.split("\0"))
    paths.discard("")
    return sorted(paths)


def _staged_paths_outside(selected: list[str]) -> "list[str] | None":
    paths = _staged_paths()
    if paths is None:
        return None
    return _paths_outside(paths, selected)


def _held(path: str, content: bytes, reviewed: "frozenset[str]") -> bool:
    """Whether content looks like a credential; in a note, lines someone reviewed do not count.

    Only notes: the reviewed lines came from notes, and settings or scripts
    are where a real key would sit.
    """
    if path.startswith(f"{MEMORY_SCOPE}/") and path.endswith(".md"):
        return carries_unreviewed_secret(content, reviewed)
    return bool(_SECRET_PATTERN.search(content))


def _staged_secret_paths() -> "list[str] | None":
    paths = _staged_paths(diff_filter="ACMRTUXB")
    if paths is None:
        return None

    reviewed = reviewed_keys(SCRIPT_DIR)
    matches: list[str] = []
    for path in paths:
        result = subprocess.run(
            ["git", "-C", str(SCRIPT_DIR), "show", f":{path}"],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).decode(
                "utf-8",
                errors="replace",
            )
            text_result = subprocess.CompletedProcess(
                result.args,
                result.returncode,
                "",
                detail,
            )
            _git_failure("Scanning staged content", text_result)
            return None
        if path in _ALLOWED_SECRET_PATHS and not _matches_review(path, result.stdout):
            log_error(f"Reviewed note changed before staging: {path}; push cancelled.")
            return None
        if _held(path, result.stdout, reviewed):
            matches.append(path)
    return matches


def _staged_diff() -> "str | None":
    result = _run_repo_git(
        "diff",
        "--cached",
        "--binary",
        "--no-ext-diff",
        "--",
    )
    if result.returncode != 0:
        _git_failure("Reading staged configuration", result)
        return None
    return result.stdout


def _staged_tree() -> "str | None":
    result = _run_repo_git("write-tree")
    if result.returncode != 0:
        _git_failure("Reading the staged configuration tree", result)
        return None
    return result.stdout.strip()


def _ahead_commits(snapshot: _PushSnapshot) -> "list[str] | None":
    revision_range = (
        f"{snapshot.upstream_commit}..{snapshot.head}"
        if snapshot.upstream_commit
        else snapshot.head
    )
    result = _run_repo_git(
        "rev-list",
        "--reverse",
        revision_range,
    )
    if result.returncode != 0:
        _git_failure("Reading local commits", result)
        return None
    return result.stdout.split()


def _commit_paths(commit: str) -> "list[str] | None":
    result = _run_repo_git(
        "diff-tree",
        "--no-commit-id",
        "--name-only",
        "-z",
        "-r",
        "-m",
        "--root",
        commit,
        "--",
    )
    if result.returncode != 0:
        _git_failure(f"Scanning local commit {commit[:12]}", result)
        return None
    return [path for path in result.stdout.split("\0") if path]


def _tree_paths(commit: str) -> "set[str] | None":
    result = _run_repo_git("ls-tree", "-r", "--name-only", "-z", commit)
    if result.returncode != 0:
        _git_failure(f"Reading local commit {commit[:12]}", result)
        return None
    return {path for path in result.stdout.split("\0") if path}


def _ahead_changed_paths(commits: list[str]) -> "list[str] | None":
    paths: set[str] = set()
    for commit in commits:
        commit_paths = _commit_paths(commit)
        if commit_paths is None:
            return None
        paths.update(commit_paths)
    return sorted(paths)


def _ahead_secret_paths(commits: list[str]) -> "list[str] | None":
    reviewed = reviewed_keys(SCRIPT_DIR)
    matches: set[str] = set()
    stale: set[str] = set()
    for commit in commits:
        changed = _commit_paths(commit)
        present = _tree_paths(commit)
        if changed is None or present is None:
            return None
        for path in set(changed).intersection(present):
            result = subprocess.run(
                ["git", "-C", str(SCRIPT_DIR), "show", f"{commit}:{path}"],
                capture_output=True,
                check=False,
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout).decode(
                    "utf-8",
                    errors="replace",
                )
                text_result = subprocess.CompletedProcess(
                    result.args,
                    result.returncode,
                    "",
                    detail,
                )
                _git_failure(f"Scanning local commit {commit[:12]}", text_result)
                return None
            if _held(path, result.stdout, reviewed):
                matches.add(path)
                if path in _ALLOWED_SECRET_PATHS and (
                    not _matches_review(path, result.stdout)
                    or not _is_worktree_copy(path, commit, result.stdout)
                ):
                    stale.add(path)
    if stale:
        # 放行的是讀過的那一版(工作區的檔案);還沒推出去的舊 commit 裡別的版本沒人看過
        log_warn("A reviewed note has older, unreviewed versions in unpushed commits; not waived:")
        for path in sorted(stale):
            print(f"  {path}")
            del _ALLOWED_SECRET_PATHS[path]
    return sorted(matches)


def _is_worktree_copy(path: str, commit: str, blob: bytes) -> bool:
    """Whether the commit's version of path is the one in the worktree, the one that was read.

    Either check means the user saw that content: the same bytes, or the
    same blob as git would store the worktree file (a CRLF checkout under
    core.autocrlf). hash-object alone misses a blob that itself holds CRLF.
    """
    try:
        if (SCRIPT_DIR / path).read_bytes() == blob:
            return True
    except OSError:
        return False
    stored = _run_repo_git("hash-object", f"--path={path}", "--", path)
    committed = _run_repo_git("rev-parse", "--verify", f"{commit}:{path}")
    return (
        stored.returncode == 0 and committed.returncode == 0
        and stored.stdout.strip() == committed.stdout.strip()
    )


def _ahead_diff(snapshot: _PushSnapshot) -> "str | None":
    if not snapshot.upstream_commit:
        empty_tree = subprocess.run(
            [
                "git",
                "-C",
                str(SCRIPT_DIR),
                "hash-object",
                "-t",
                "tree",
                "--stdin",
            ],
            input="",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if empty_tree.returncode != 0:
            _git_failure("Creating an empty comparison tree", empty_tree)
            return None
        result = _run_repo_git(
            "diff",
            "--binary",
            "--no-ext-diff",
            empty_tree.stdout.strip(),
            snapshot.head,
            "--",
        )
    else:
        result = _run_repo_git(
            "diff",
            "--binary",
            "--no-ext-diff",
            f"{snapshot.upstream_commit}..{snapshot.head}",
            "--",
        )
    if result.returncode != 0:
        _git_failure("Reading local commit changes", result)
        return None
    return result.stdout


def _push_snapshot() -> "_PushSnapshot | None":
    branch = _run_repo_git("symbolic-ref", "--quiet", "--short", "HEAD")
    head = _run_repo_git("rev-parse", "HEAD")
    if branch.returncode != 0:
        log_error("Data repository is in detached HEAD state; push cancelled.")
        return None
    if head.returncode != 0:
        _git_failure("Reading the current data repository commit", head)
        return None
    branch_name = branch.stdout.strip()

    if configured_remote_provider() == "gdrive":
        from .gdrive_client import GDriveClient

        if branch_name != "main":
            log_error("Google Drive data repository must use the main branch.")
            return None
        client = GDriveClient()
        head_info = client.get_head_info()
        remote_commit = (head_info or {}).get("commit", "")
        return _PushSnapshot(
            branch=branch_name,
            head=head.stdout.strip(),
            upstream_remote="gdrive",
            upstream_ref=branch_name,
            upstream_commit=remote_commit,
        )

    upstream_remote = _run_repo_git(
        "config",
        "--get",
        f"branch.{branch_name}.remote",
    )
    upstream_ref = _run_repo_git(
        "config",
        "--get",
        f"branch.{branch_name}.merge",
    )
    upstream_commit = _run_repo_git("rev-parse", "@{upstream}")
    for action, result in (
        ("Reading the current upstream remote", upstream_remote),
        ("Reading the current upstream branch", upstream_ref),
        ("Reading the current upstream commit", upstream_commit),
    ):
        if result.returncode != 0:
            _git_failure(action, result)
            return None
    return _PushSnapshot(
        branch=branch_name,
        head=head.stdout.strip(),
        upstream_remote=upstream_remote.stdout.strip(),
        upstream_ref=upstream_ref.stdout.strip(),
        upstream_commit=upstream_commit.stdout.strip(),
    )


def _validate_ahead_push(
    selected: list[str],
    commits: list[str],
    snapshot: _PushSnapshot,
) -> bool:
    revision_range = (
        f"{snapshot.upstream_commit}..{snapshot.head}"
        if snapshot.upstream_commit
        else snapshot.head
    )
    merges = _run_repo_git(
        "rev-list",
        "--min-parents=2",
        revision_range,
    )
    if merges.returncode != 0:
        _git_failure("Checking local commit history", merges)
        return False
    if merges.stdout.strip():
        log_error("Local commit range contains a merge commit; push cancelled.")
        log_info("Review and publish this history manually with Git")
        return False

    paths = _ahead_changed_paths(commits)
    if paths is None:
        return False

    outside = _paths_outside(paths, selected)
    if outside:
        log_error("Local commits contain paths outside the selected tools:")
        for path in outside:
            print(f"  {path}")
        log_info(f"Run {ENTRYPOINT} push all if every listed path is intentional")
        return False

    credentials = _credential_paths(paths)
    if credentials:
        log_error("Local commits contain credential files; push cancelled:")
        for path in credentials:
            print(f"  {path}")
        return False

    secret_paths = _ahead_secret_paths(commits)
    if secret_paths is None:
        return False
    secret_paths = _without_reviewed(secret_paths)
    if secret_paths:
        if _ALLOW_SECRET_PATHS:
            log_warn("Credential-content check skipped (--allow-secrets):")
            for path in secret_paths:
                print(f"  {path}")
        else:
            log_error("Potential credential content exists in local commits:")
            for path in secret_paths:
                print(f"  {path}")
            log_info(
                "False positive (docs/examples)? Re-run with "
                f"{ENTRYPOINT} push --allow-secrets after reviewing the list"
            )
            return False

    if snapshot.upstream_commit:
        check = _run_repo_git(
            "diff",
            "--check",
            f"{snapshot.upstream_commit}..{snapshot.head}",
            "--",
        )
    else:
        check = _run_repo_git("diff-tree", "--check", "--root", snapshot.head)
    _warn_whitespace_issues(check)
    return True


def _ahead_push_matches(
    snapshot: _PushSnapshot,
    selected: list[str],
    commits: list[str],
) -> bool:
    operation = _repository_operation()
    if operation is not None:
        log_error("Data repository Git state changed after review; push cancelled.")
        return False

    status = _run_repo_git("status", "--porcelain=v1", "--untracked-files=all")
    if status.returncode != 0:
        _git_failure("Reading repository status", status)
        return False
    if status.stdout.strip():
        log_error("Data repository changed after review; push cancelled.")
        return False

    if configured_remote_provider() == "git":
        fetch = _run_repo_git("fetch", "--quiet")
        if fetch.returncode != 0:
            _git_failure("Refreshing repository updates", fetch)
            return False

    current = _push_snapshot()
    if current is None:
        return False
    if current != snapshot:
        log_error("Local commits or upstream changed after review; push cancelled.")
        return False
    current_commits = _ahead_commits(snapshot)
    if current_commits != commits:
        log_error("Local commit range changed after review; push cancelled.")
        return False
    return _validate_ahead_push(selected, commits, snapshot)


def _validate_staged_push(
    selected: list[str], held: "set[str] | None" = None,
) -> bool:
    """Whether what is staged may be committed.

    A memory-only push may leave notes out instead of stopping; it records
    them in ``held``, which the caller passes again to the check before the
    commit. Without ``held`` no staged note is left out. A push that does not
    select memory also ignores the uncommitted notes a memory push would
    leave out (see ``_held_notes``) when looking for changes left behind.
    """
    if MEMORY_SCOPE in selected:
        staged = _staged_paths()
        if staged is None or not _memory_root_available(selected, staged):
            return False
    outside = _staged_paths_outside(selected)
    if outside is None:
        return False
    if outside:
        log_error("Staged paths outside the selected tools; push cancelled:")
        for path in outside:
            print(f"  {path}")
        return False

    credentials = _staged_credentials()
    if credentials:
        log_error("Credential files would be committed; push cancelled:")
        for path in credentials:
            print(f"  {path}")
        return False

    secret_paths = _staged_secret_paths()
    if secret_paths is None:
        return False
    secret_paths = _without_reviewed(secret_paths)
    if secret_paths:
        if _ALLOW_SECRET_PATHS:
            log_warn("Credential-content check skipped (--allow-secrets):")
            for path in secret_paths:
                print(f"  {path}")
        elif held is None or not _hold_back_notes(selected, secret_paths, held):
            log_error(
                "Potential credential content would be committed; push cancelled:"
            )
            for path in secret_paths:
                print(f"  {path}")
            log_info(
                "False positive (docs/examples)? Re-run with "
                f"{ENTRYPOINT} push --allow-secrets after reviewing the list"
            )
            return False

    # 只推記憶時(排程走的就是這條)才把檢查縮到那個目錄:設定目錄裡還沒決定
    # 要不要提交的改動,不該讓沒人看著的排程整晚推不出去。其他範圍維持原樣,
    # 連 repo 根目錄的檔案都要算進去 —— 那是人在選,漏掉一塊值得停下來說。
    scope = [f"{MEMORY_SCOPE}/"] if selected == [MEMORY_SCOPE] else []
    unstaged = _run_repo_git("diff", "--name-only", "-z", "--", *scope)
    untracked = _run_repo_git(
        "ls-files", "-z", "--others", "--exclude-standard", "--", *scope
    )
    left = {
        path for path in (unstaged.stdout + untracked.stdout).split("\0") if path
    } - (held or set())  # 刻意留下的筆記不算意外
    if MEMORY_SCOPE not in selected:
        # 沒選記憶的推送不碰記憶目錄:那些改動留給 memory push(preflight 已講過)
        left = {path for path in left if not path.startswith(f"{MEMORY_SCOPE}/")}
    if unstaged.returncode != 0 or untracked.returncode != 0 or left:
        log_error("Unexpected repository changes remain after staging; push cancelled.")
        return False

    check = _run_repo_git("diff", "--cached", "--check")
    _warn_whitespace_issues(check)
    return True


def _matches_review(path: str, blob: bytes) -> bool:
    return hashlib.sha256(blob).digest() in _ALLOWED_SECRET_PATHS[path]


def _place_reviewed(paths: "frozenset[str]") -> "dict[str, frozenset[bytes]] | None":
    """Spell each --allow-secret-path as the check names notes: memory/... in the data repository.

    The hint names notes that way, but people copy the path they can open,
    ~/.claude/shared-memory/... or the real one; compared as typed it matched
    nothing and the note stayed held with no word why (2026-12-10). The
    waiver skips a credential check, so a path it cannot place stops the push.
    """
    repo = Path(os.path.realpath(SCRIPT_DIR))
    placed: dict[str, frozenset[bytes]] = {}
    for raw in sorted(paths):
        text = os.path.expanduser(raw)
        if WINDOWS_MODE:
            from .memory_hooks import _from_msys_path

            text = _from_msys_path(text) or text
        # 相對路徑和絕對路徑走同一套:都先解開連結,再看落在哪裡
        candidate = Path(text) if os.path.isabs(text) else SCRIPT_DIR / text.replace("\\", "/")
        try:
            relative: str | None = Path(os.path.realpath(candidate)).relative_to(repo).as_posix()
        except ValueError:
            relative = None
        if relative is None or not relative.startswith(f"{MEMORY_SCOPE}/"):
            log_error(
                f"--allow-secret-path {raw}: not a note in the data repository's "
                f"{MEMORY_SCOPE}/; push cancelled."
            )
            log_info(
                f"Name it as the notice does ({MEMORY_SCOPE}/projects/...), "
                "or by its path under ~/.claude/shared-memory"
            )
            return None
        # 放行要指向一份看得到、讀過的筆記:目錄、連結、還不存在的名字都不算
        if candidate.is_symlink() or is_reparse_point(candidate) or not candidate.is_file():
            log_error(f"--allow-secret-path {raw}: no such note (a regular file); push cancelled.")
            return None
        ignored = _run_repo_git("check-ignore", "-q", "--", relative)
        if ignored.returncode != 1:
            # 0 是被忽略(不會同步,不必放行);其他是 git 答不出來,寧可停下
            log_error(f"--allow-secret-path {raw}: not a note that syncs; push cancelled.")
            return None
        # Pin the note before fetch, automatic merging or a journal writer can
        # change it. Git may store a CRLF checkout as LF in the index.
        try:
            content = candidate.read_bytes()
        except OSError as exc:
            log_error(f"Cannot read reviewed note {relative}: {exc}")
            return None
        placed[relative] = frozenset(
            hashlib.sha256(version).digest()
            for version in (content, content.replace(b"\r\n", b"\n"))
        )
    return placed


def remember_reviewed_lines(paths: "frozenset[str]") -> None:
    """Keep the flagged lines of the notes someone just reviewed, so the same line elsewhere passes.

    Read from the commit this push sent, by its SHA, never the working copy,
    HEAD or a later upstream: those lines were never reviewed. Written after the push, in the memory directory, so
    the next memory push takes the list to the other machines.
    """
    from .memory_paths import _write_text_atomic, assert_plain_path
    from .safety import REVIEWED_FILE, reviewed_keys_of

    # 只讀這次推送送出的那一版:HEAD 之後可能多了本機 commit,上游也可能已經是別台推的
    sha = _PUSHED_SHA
    if not sha:
        return
    contents = []
    for path in sorted(paths):
        if not (path.startswith(f"{MEMORY_SCOPE}/") and path.endswith(".md")):
            continue
        blob = subprocess.run(
            ["git", "-C", str(SCRIPT_DIR), "show", f"{sha}:{path}"], capture_output=True, check=False,
        )
        if blob.returncode == 0:
            contents.append(blob.stdout)
    added = reviewed_keys_of(contents)
    known = reviewed_keys(SCRIPT_DIR)
    if not added - known:
        return
    target = SCRIPT_DIR / REVIEWED_FILE
    try:
        assert_plain_path(target, directory=False)
        _write_text_atomic(target, "".join(f"{key}\n" for key in sorted(known | added)))
    except (OSError, RuntimeError) as exc:
        log_warn(f"Could not remember the reviewed lines ({exc}); the next copy will be held again")


def _without_reviewed(secret_paths: list[str]) -> list[str]:
    """Drop the paths someone read and named as false positives (--allow-secret-path).

    --allow-secrets waives the check for the whole push, so a real key in
    another file would go with the false positive that prompted it.
    """
    reviewed = [path for path in secret_paths if path in _ALLOWED_SECRET_PATHS]
    if reviewed:
        log_warn("Credential-content check skipped for the reviewed paths (--allow-secret-path):")
        for path in reviewed:
            print(f"  {path}")
    return [path for path in secret_paths if path not in _ALLOWED_SECRET_PATHS]


def _held_notes(paths: "list[str] | set[str]") -> "set[str]":
    """The paths among these that a memory push would leave out.

    Notes that look like a credential, but not an index: a credential in the
    index stops a memory push instead, so it is a change still waiting. Also
    the old name of such a note that was moved or archived, because a memory
    push leaves that deletion out together with the note.
    """
    from .memory_index import carries_secret

    # git 的路徑一律用 /,不能把檔名裡的反斜線當成目錄
    notes = [path for path in paths if path.startswith(f"{MEMORY_SCOPE}/")]
    held = {
        path for path in notes
        if path.rsplit("/", 1)[-1] != INDEX_NAME and carries_secret(SCRIPT_DIR / path)
    }
    names = {path.rsplit("/", 1)[-1] for path in held}
    moved = {
        path for path in notes
        if path not in held
        and path.rsplit("/", 1)[-1] in names
        and not os.path.lexists(SCRIPT_DIR / path)
    }
    return held | moved


def _hold_back_notes(selected: list[str], paths: list[str], held: "set[str]") -> bool:
    """A memory-only push leaves out notes that look like they carry a credential.

    One journal line quoting a token used to cancel the whole notebook, night
    after night, on one Windows machine: none of that machine's handoffs reached
    the others. Notes are independent of each other, so the rest can go; a
    tool's settings are not, and a push that names a tool still stops.
    """
    if selected != [MEMORY_SCOPE] or _paths_outside(paths, selected):
        return False
    # 索引留下、它連到的筆記卻推出去,別台就找不到那些筆記;索引被判定就整次停
    if any(path.rsplit("/", 1)[-1] == INDEX_NAME for path in paths):
        return False
    paths = paths + _rename_sources(paths)
    reset = _run_repo_git("reset", "-q", "--", *(f":(literal){path}" for path in paths))
    if reset.returncode != 0:
        _git_failure("Leaving out notes with credential content", reset)
        return False
    held.update(paths)
    log_warn("These notes look like they carry a credential; left out of this push, the rest goes as usual:")
    push_review._print_capped(paths)
    from .autopush import allow_line

    log_info(
        "Remove the value from the note (and replace the credential if it is real); "
        "a note you read and found to be a false positive goes with:"
    )
    waivable = [path for path in paths if os.path.lexists(SCRIPT_DIR / path)]
    if not waivable:
        pass  # 被擋的都只剩舊名(已搬走或刪掉):沒有一份可以放行
    elif not any(_unsafe_in_a_command(path) for path in waivable):
        print(f"  {allow_line(waivable)}")
    else:
        # 檔名有控制字元時印出來的指令貼回 shell 會變成另一個名字,不如請人先改名
        log_info("A note's file name has control characters; rename it, then push again to get the line")
    return True


def _unsafe_in_a_command(path: str) -> bool:
    """Characters a pasted command would not carry back as typed: controls, format marks, raw bytes.

    A full-width or no-break space is not printable to Python, but shlex
    quotes it and it pastes back fine, so it does not count.
    """
    import unicodedata

    # 反斜線會被放行時當成路徑分隔換成 /,貼回去就變成另一個名字
    return "\\" in path or any(
        unicodedata.category(char) in ("Cc", "Cf") or "\udc80" <= char <= "\udcff"
        for char in path
    )


def _rename_sources(paths: list[str]) -> list[str]:
    """The old names of staged renames into these paths.

    Holding back only the new name would leave the deletion of the old one
    staged: the note would vanish from the remote while its copy stays here.
    """
    renames = _run_repo_git(
        "diff", "--cached", "--name-status", "-M", "-z", "--", f"{MEMORY_SCOPE}/"
    )
    if renames.returncode != 0:
        return []
    targets = set(paths)
    names = {path.rsplit("/", 1)[-1] for path in paths}
    sources = []
    fields = iter(renames.stdout.split("\0"))
    # -M 沒帶 -C,不會有 C;R 後面跟舊名、新名兩欄,其他狀態只跟一欄
    for status in fields:
        path = next(fields, "")
        if status.startswith("R"):
            if next(fields, "") in targets:
                sources.append(path)
        # 小檔案改了內容再搬,git 認不出是改名;歸檔是同名搬進 archive/,用檔名對
        elif status == "D" and path.rsplit("/", 1)[-1] in names:
            sources.append(path)
    return sources


def _warn_whitespace_issues(check: subprocess.CompletedProcess) -> None:
    # 同步的內容包含第三方 skill 文件,行尾空白/檔尾空行不該擋 push;
    # 保留提示讓使用者知道,但不再視為致命錯誤。
    if check.returncode == 0:
        return
    detail = check.stdout.strip() or check.stderr.strip()
    if detail:
        log_warn("Whitespace issues in the synced content (not blocking):")
        for line in detail.splitlines()[:10]:
            print(f"  {line}")
