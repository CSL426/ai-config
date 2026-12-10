"""pull / sync command and the shared data-repo Git helpers."""

import os
import re
import subprocess
from pathlib import Path

from ..console import log_error, log_header, log_info, log_success
from ..identical_incoming import printable, step_aside_identical
from ..paths import ENTRYPOINT, SCRIPT_DIR
from .status import show_status

_GIT_URL_CREDENTIALS = re.compile(r"(https?://)[^/@\s]+@")


def _repository_operation(repo_dir: "Path | None" = None) -> "str | None":
    git_dir = _run_repo_git("rev-parse", "--git-dir", repo_dir=repo_dir)
    if git_dir.returncode != 0:
        _git_failure("Reading repository metadata", git_dir)
        return "<invalid>"

    markers = (
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("MERGE_HEAD", "merge"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
        ("BISECT_LOG", "bisect"),
        ("sequencer", "sequenced Git operation"),
    )
    git_dir_path = Path(git_dir.stdout.strip())
    if not git_dir_path.is_absolute():
        git_dir_path = (repo_dir or SCRIPT_DIR) / git_dir_path
    for marker, operation in markers:
        if (git_dir_path / marker).exists():
            return operation
    return None


def _pull_preflight() -> "tuple[int, int] | None":
    operation = _repository_operation()
    if operation is not None:
        if operation != "<invalid>":
            log_error(f"Data repository has a {operation} in progress; pull cancelled.")
        return None

    # 只看已追蹤檔案的改動:fast-forward 不會碰到未追蹤的新檔,
    # 拿它們擋 pull 等於還沒 push 過的新技能會讓人完全無法更新。
    status = _run_repo_git("status", "--porcelain=v1", "--untracked-files=no")
    if status.returncode != 0:
        _git_failure("Reading repository status", status)
        return None
    # 已追蹤檔案有修改也不先擋:git 的 fast-forward 只在遠端動到同一批檔案時
    # 才會拒絕,而且拒絕時本機修改原封不動。讓 git 判斷,重疊時再解釋。
    report_dirty_tracked(clear_phantom_changes(status.stdout))

    untracked = _run_repo_git("ls-files", "--others", "--exclude-standard")
    if untracked.returncode == 0 and untracked.stdout.strip():
        count = len(untracked.stdout.strip().splitlines())
        log_info(
            f"有 {count} 個尚未保存的新檔案,pull 不會動到它們"
            f"(要保存請執行 {ENTRYPOINT} push)"
        )

    branch = _run_repo_git("symbolic-ref", "--quiet", "--short", "HEAD")
    if branch.returncode != 0:
        log_error("Data repository is in detached HEAD state; pull cancelled.")
        return None

    upstream = _run_repo_git(
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{upstream}",
    )
    if upstream.returncode != 0:
        log_error("Current data repository branch has no upstream; pull cancelled.")
        return None

    fetch = _run_repo_git("fetch", "--quiet")
    if fetch.returncode != 0:
        _git_failure("Fetching repository updates", fetch)
        _hint_remote_access(fetch)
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
        ahead_text, behind_text = counts.stdout.split()
        return int(ahead_text), int(behind_text)
    except ValueError:
        log_error("Could not determine whether the data repository is synchronized.")
        return None


def do_sync(tool: str) -> int:
    from ..config import configured_remote_provider

    try:
        if configured_remote_provider() == "gdrive":
            from ..gdrive_sync import gdrive_pull

            return gdrive_pull(SCRIPT_DIR, tool)

        log_header("Sync repository changes")
        counts = _pull_preflight()
        if counts is None:
            return 1
    except FileNotFoundError:
        log_error("git command not found. Please install git.")
        return 1
    except Exception as exc:  # noqa: BLE001 - top-level guard must not crash
        log_error(f"Failed to synchronize repository: {exc}")
        return 1

    ahead, behind = counts
    if ahead:
        log_error(
            "Data repository is not safe to fast-forward "
            f"(ahead {ahead}, behind {behind}); pull cancelled."
        )
        if behind:
            log_info("Resolve the diverged branch manually before pulling")
        else:
            log_info(f"Run {ENTRYPOINT} push to publish the local commits")
        return 1

    if behind:
        if not fast_forward_to_upstream(behind):
            return 1
    else:
        log_success("Data repository is already up to date")

    print()
    show_status(tool)

    print()
    log_info(f"Run {ENTRYPOINT} apply to deploy")
    return 0


def fast_forward_to_upstream(behind: int) -> bool:
    """Fast-forward the data repository to its fetched upstream; False leaves it as it was.

    git refuses when the incoming commits touch a file changed here, and the
    local change stays untouched; untracked files identical to incoming ones
    step aside first and come back if the merge is refused.
    """
    # 同一個 commit 比對、也同一個 commit 合併:中途有人 fetch 也不會比錯對象
    target = _run_repo_git("rev-parse", "--verify", "@{upstream}").stdout.strip()
    clobbered = _ignored_files_overwritten(target)
    if clobbered is None or clobbered:
        if clobbered:
            log_error("Fast-forwarding would overwrite these ignored local files; cancelled:")
            for path in clobbered:
                print(f"  {path}")
            log_info("Move them aside (or commit them) and run it again")
        else:
            log_error("Could not check ignored files against the incoming commits; cancelled.")
        return False
    aside = step_aside_identical(SCRIPT_DIR, target)
    try:
        fast_forward = _run_repo_git("merge", "--ff-only", target)
    except (OSError, subprocess.SubprocessError) as exc:
        # 逾時或啟動失敗也要把挪開的檔案放回去,不然只有 git 拒絕時才會還原
        aside.undo()
        log_error(f"Fast-forwarding repository updates failed: {exc}")
        return False
    if fast_forward.returncode != 0:
        aside.undo()
        if not explain_merge_refusal(fast_forward):
            _git_failure("Fast-forwarding repository updates", fast_forward)
        return False
    report_stepped_aside(aside.paths)
    log_success(
        f"Data repository fast-forwarded by {behind} "
        f"{'commit' if behind == 1 else 'commits'}"
    )
    return True


def _ignored_files_overwritten(target: str) -> "list[str] | None":
    """Ignored local files the incoming commits would replace with other content.

    git's fast-forward overwrites an ignored file without a word: a machine
    that once ignored its journals locally would lose this machine's copy
    the day another machine commits that path (review, 2026-12-10). A file
    the incoming commit writes with the same bytes is not a loss.
    """
    ignored = _run_repo_git("ls-files", "-z", "--others", "--ignored", "--exclude-standard")
    incoming = _run_repo_git("diff", "-z", "--name-only", "--no-renames", "HEAD", target)
    if ignored.returncode != 0 or incoming.returncode != 0:
        return None
    changed = {path for path in incoming.stdout.split("\0") if path}
    lost = []
    for path in sorted(path for path in ignored.stdout.split("\0") if path in changed):
        theirs = subprocess.run(
            ["git", "-C", str(SCRIPT_DIR), "show", f"{target}:{path}"],
            capture_output=True, check=False, timeout=60,
        )
        try:
            same = theirs.returncode == 0 and (SCRIPT_DIR / path).read_bytes() == theirs.stdout
        except OSError:
            same = False
        if not same:
            lost.append(path)
    return lost


def _run_repo_git(
    *args: str,
    repo_dir: "Path | None" = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir or SCRIPT_DIR), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        # 沒有終端機時要明確失敗,不要停在那裡等帳密。排程跑起來時
        # 沒有人可以回答,git 會靜止到工作被砍掉為止
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        timeout=600,
    )


def _remote_is_read_only() -> bool:
    """Whether the remote refuses writes, checked without changing it.

    A dry-run push asks the server for a decision but sends no objects and
    creates no ref, so this is safe to run before every push.
    """
    result = _run_repo_git(
        "push", "--dry-run", "--porcelain", "origin", "HEAD:refs/heads/main"
    )
    if result.returncode == 0:
        return False
    detail = (result.stderr + result.stdout).lower()
    return any(
        marker in detail
        for marker in ("denied", "permission", "403", "unauthorized", "read-only")
    )


_REMOTE_REFUSED = (
    "repository not found",
    "authentication failed",
    "could not read username",
    "permission denied",
    "403",
    "publickey",
)


def _hint_remote_access(result: subprocess.CompletedProcess[str]) -> None:
    """After a refused fetch, say what to do instead of only what failed.

    A private repository answers an anonymous or wrong-account request
    with "not found", which reads like a typo rather than a login problem.
    """
    detail = (result.stderr + result.stdout).lower()
    if not any(marker in detail for marker in _REMOTE_REFUSED):
        return
    log_info("遠端拒絕存取:資料儲存庫可能是私有的,這台還沒有能讀取它的帳號憑證。")
    log_info(
        f"執行 {ENTRYPOINT} login <GitHub 帳號> 把帳號綁到資料儲存庫,"
        "或在 Desktop 的設定裡選擇帳號。"
    )


def report_stepped_aside(paths: list) -> None:
    if not paths:
        return
    log_info(f"有 {len(paths)} 個尚未保存的修改跟遠端的一模一樣(例如兩台都歸檔了同一份交接),改用遠端那份:")
    for path in paths:
        print(f"  {printable(path)}")


def clear_phantom_changes(porcelain: str) -> str:
    """Drop worktree edits that have no content, returning the rest of the status.

    On Windows with core.autocrlf, any rewrite of a tracked file (acg's own
    init included) leaves it marked modified while ``git diff`` shows nothing.
    Those marks made git refuse the fast-forward, and the advice was to push
    first, which a repository behind its upstream cannot do: a deadlock the
    user never caused. ``checkout --`` keeps the bytes and clears the mark.
    """
    kept = []
    cleared = []
    for line in porcelain.splitlines():
        path = line[3:]
        if line[:2] != " M" or not path:
            kept.append(line)
            continue
        # 只有工作區改動、且 diff 沒有內容,才是幽靈;真的改動 diff 會回 1
        if _run_repo_git("diff", "--quiet", "--", path).returncode != 0:
            kept.append(line)
            continue
        if _run_repo_git("checkout", "--", path).returncode == 0:
            cleared.append(path)
        else:
            kept.append(line)
    if cleared:
        log_info(f"有 {len(cleared)} 個檔案只有換行差異、沒有實質修改,已自動清除:")
        for path in cleared:
            print(f"  {path}")
    return "\n".join(kept)


def report_dirty_tracked(porcelain: str) -> list[str]:
    """Tell the user which tracked files carry unsaved changes; return them."""
    dirty = [line[3:] for line in porcelain.splitlines() if line.strip()]
    if not dirty:
        return dirty
    log_info(f"有 {len(dirty)} 個尚未保存的修改;遠端沒有動到同一批檔案時 pull 照常進行")
    for path in dirty[:8]:
        print(f"  {path}")
    if len(dirty) > 8:
        print(f"  … 另有 {len(dirty) - 8} 個")
    return dirty


_OVERWRITE_MARKERS = (
    "would be overwritten by merge",
    "would be overwritten by checkout",
    "please commit your changes or stash them",
)


def explain_merge_refusal(result: subprocess.CompletedProcess[str]) -> bool:
    """After a refused fast-forward, say which local edits collided and what to do.

    git already kept the working tree intact; the job here is to turn its
    message into the next command rather than leave people at 'cancelled'.
    """
    text = result.stderr + result.stdout
    if not any(marker in text.lower() for marker in _OVERWRITE_MARKERS):
        return False
    files = [
        line.strip()
        for line in text.splitlines()
        if line.startswith(("\t", "    ")) and line.strip()
    ]
    log_error("遠端也改了這些本機尚未保存的檔案,pull 取消,本機修改保留:")
    for path in files:
        print(f"  {path}")
    # 走到這裡代表落後遠端,push 會拒絕,叫人先 push 就是死路(記憶檔也一樣);
    # 一模一樣的改動已經先讓開了,剩下的是兩邊內容真的不同
    log_info(
        "這些檔案本機與遠端改得不一樣,push 會因落後遠端而拒絕;"
        f"請在資料庫({SCRIPT_DIR})commit 本機修改後執行 git pull --rebase 解決衝突,"
        "或放棄本機修改後重試"
    )
    return True


def _git_failure(action: str, result: subprocess.CompletedProcess[str]) -> None:
    detail = result.stderr.strip() or result.stdout.strip() or "unknown Git error"
    detail = _GIT_URL_CREDENTIALS.sub(r"\1***@", detail)
    log_error(f"{action} failed: {detail}")
