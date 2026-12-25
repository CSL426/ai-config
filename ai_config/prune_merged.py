"""Preview or remove local worktrees and branches with merged GitHub PR evidence."""

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from . import codex_archive
from .console import log_error
from .subproc import UTF8

_LIMIT = 10000
# SHA-1, or SHA-256: GitHub offers it for new repositories and Git 3.0 makes it the default
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_TIMEOUT = 120
_CACHE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", "node_modules", ".venv"}


@dataclass(frozen=True)
class Target:
    branch: str
    sha: str
    path: Path | None = None
    protected: str = ""

    @property
    def label(self) -> str:
        if self.path is None:
            return self.branch
        return f"{self.path.as_posix()} ({self.branch or 'detached'})"


def _run(repo: Path, *argv: str) -> str:
    try:
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            argv, cwd=repo, input="", text=True, **UTF8, capture_output=True, check=False, timeout=_TIMEOUT,
                env={**os.environ, "GH_HOST": "github.com", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
                 "GH_PROMPT_DISABLED": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0"},
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{argv[0]} 逾時，沒有刪除任何東西") from None
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"{argv[0]} {argv[1]} 失敗")
    if "\ufffd" in result.stdout:
        raise RuntimeError("無法完整解碼查詢結果")
    return result.stdout


def _git(repo: Path, *args: str) -> str:
    # A repository can name a command in core.fsmonitor; status must not run it.
    return _run(repo, "git", "-c", "core.fsmonitor=false", *args)


def _trees(repo: Path) -> list[Target]:
    trees = []
    raw = _git(repo, "worktree", "list", "--porcelain", "-z")
    for block in raw.rstrip("\0").split("\0\0"):
        fields = {}
        for field in block.split("\0"):
            key, _, value = field.partition(" ")
            fields[key] = value
        if not fields.get("worktree") or "bare" in fields:
            raise RuntimeError("無法辨識主 checkout")
        path = Path(fields["worktree"])
        branch = fields.get("branch", "").removeprefix("refs/heads/")
        reason = ""
        if not trees:
            reason = "主 checkout"
        elif "locked" in fields:
            reason = "worktree 已鎖定"
        elif "prunable" in fields or not path.is_dir():
            reason = "worktree 目錄不存在"
        elif not branch and "detached" not in fields:
            raise RuntimeError(f"無法辨識 {path.as_posix()} 的 HEAD")
        trees.append(Target(branch, fields.get("HEAD", ""), path, reason))
    return trees


def _targets(repo: Path) -> list[Target]:
    items = _trees(repo)
    checked_out = {tree.branch for tree in items}
    refs = _git(repo, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", "refs/heads/")
    for line in refs.splitlines():
        ref, sha, link = line.split("\0")
        branch = ref.removeprefix("refs/heads/")
        if branch not in checked_out:
            items.append(Target(branch, sha, protected="符號參照" if link else ""))
    return items


@dataclass
class Pulls:
    slug: str
    bases: set[str]
    busy: set[str]
    open_heads: set[str]
    merged: dict[tuple[str, str], list[tuple[int, str, str]]]


def _pulls(repo: Path, slug: str, state: str) -> list[dict]:
    fields = "headRefName,baseRefName,headRefOid"
    if state == "merged":
        fields += ",number,mergeCommit"
    rows = json.loads(_run(repo, "gh", "pr", "list", "--repo", f"github.com/{slug}",
                           "--state", state, "--json", fields, "--limit", str(_LIMIT)))
    if not isinstance(rows, list) or len(rows) >= _LIMIT:
        raise RuntimeError(f"{state} PR 清單不完整")
    for row in rows:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) and row[key] for key in ("headRefName", "baseRefName", "headRefOid")
        ) or not _OBJECT_ID.fullmatch(row["headRefOid"]):
            raise RuntimeError(f"{state} PR 欄位不完整")
    return rows


def _github(repo: Path) -> Pulls:
    remote = _git(repo, "remote", "get-url", "origin").strip()
    match = re.fullmatch(
        r"(?:https://(?:[\w.-]+(?::[^@/]*)?@)?github\.com(?::443)?/"
        r"|ssh://git@(?P<url_host>[A-Za-z0-9][\w.-]*)(?::\d+)?/"
        r"|git@(?P<scp_host>[A-Za-z0-9][\w.-]*):)"
        r"(?P<slug>[\w-]+/[\w.-]+?)(?:\.git)?/?", remote, re.ASCII,
    )
    if not match or match["slug"].split("/")[1] in {".", ".."}:
        raise RuntimeError("無法從 origin 確認 github.com repo")
    host, slug = match["url_host"] or match["scp_host"], match["slug"]
    if host:
        # Any SSH host, github.com included, can be remapped to Enterprise in ssh config.
        config = _run(repo, "ssh", "-G", host)
        if not {"hostname github.com", "hostname ssh.github.com"} & set(config.splitlines()):
            raise RuntimeError("SSH 別名未指向 github.com")
    view = json.loads(_run(repo, "gh", "repo", "view", f"github.com/{slug}", "--json", "defaultBranchRef"))
    default = view["defaultBranchRef"]["name"]
    if not isinstance(default, str) or not default:
        raise RuntimeError("找不到 GitHub 預設分支")
    _git(repo, "check-ref-format", f"refs/heads/{default}")
    bases = {default, "dev", "develop", "main", "master"}
    merged = {}
    for row in _pulls(repo, slug, "merged"):
        base, number, commit = row["baseRefName"], row["number"], row["mergeCommit"]
        if base not in bases or commit is None:
            continue
        if type(number) is not int or number < 1 or not _OBJECT_ID.fullmatch(commit["oid"]):
            raise RuntimeError("無法辨識合併 PR 的編號或 SHA")
        key = row["headRefName"], row["headRefOid"]
        merged.setdefault(key, []).append((number, base, commit["oid"]))
    opened = _pulls(repo, slug, "open")
    busy = {row[key] for row in opened for key in ("headRefName", "baseRefName")}
    return Pulls(slug, bases, busy, {row["headRefOid"] for row in opened}, merged)


def _api(repo: Path, endpoint: str) -> dict | None:
    """One GitHub object, or None when GitHub no longer has it."""
    try:
        return json.loads(_run(repo, "gh", "api", "--hostname", "github.com", endpoint))
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):
            return None
        raise


def _evidence(repo: Path, item: Target, pulls: Pulls) -> tuple[str, str]:
    if item.protected:
        return item.protected, ""
    if not item.branch:
        return "detached worktree", ""
    if item.branch in pulls.bases:
        return "長期分支", ""
    if item.branch in pulls.busy or item.sha in pulls.open_heads:
        return "仍有 open PR 使用", ""
    matches = pulls.merged.get((item.branch, item.sha))
    if not matches:
        return "缺少名稱和 SHA 相符且合併至長期分支的 PR", ""
    reason = "長期分支未保留合併 commit"
    for number, base, oid in matches:
        # Compare against the branch's SHA: a bare name could resolve to a tag.
        name = quote(base, safe="")
        ref = _api(repo, f"repos/{pulls.slug}/git/ref/heads/{name}")
        result = ref and _api(repo, f"repos/{pulls.slug}/compare/{oid}...{ref['object']['sha']}")
        if result is None:
            reason = "遠端查不到 base 分支或合併 commit"
        elif result["status"] in {"ahead", "identical"}:
            return "", f"PR #{number} → {base}"
    return reason, ""


_OPERATIONS = {
    "rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD",
    "REVERT_HEAD", "BISECT_LOG", "BISECT_START", "sequencer",
}


def _inventory(repo: Path) -> tuple[list[Target], set[Path]]:
    items = _targets(repo)
    # A rebase detaches HEAD, making its branch look unused. Inspect even
    # locked or unavailable linked checkouts through their admin directories.
    common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip("\n"))
    try:
        linked = list((common / "worktrees").iterdir())
    except FileNotFoundError:
        linked = []
    for directory in [common, *(entry for entry in linked if entry.is_dir())]:
        if _OPERATIONS.intersection(os.listdir(directory)):
            raise RuntimeError(f"{directory.as_posix()} 有 Git 操作進行中")
    busy = set()
    for pane in codex_archive._panes():
        paths = set()
        for key in ("cwd", "foreground_cwd"):
            if pane.get(key) in (None, ""):
                continue
            if not (cwd := codex_archive._absolute(pane.get(key))):
                raise RuntimeError(f"herdr 窗格的 {key} 不是絕對路徑")
            paths.add(cwd.resolve())
        if not paths:
            raise RuntimeError("herdr 窗格缺少絕對路徑 cwd")
        busy.update(paths)
    if sys.platform == "linux":
        for proc in codex_archive._proc_entries():
            try:
                busy.add(Path(os.readlink(proc / "cwd").removesuffix(" (deleted)")).resolve())
            except OSError:
                # Exited, or privilege-dropped like `systemd --user`, whose cwd even
                # its owner cannot read. Refusing on those would make the run
                # impossible on any systemd host; the herdr inventory is the main guard.
                continue
    return items, busy


def _cache(name: str) -> bool:
    if name.endswith("/"):
        return False
    parts = PurePosixPath(name).parts
    return name.endswith((".pyc", ".egg-info")) or any(
        part in _CACHE_DIRS or part.endswith(".egg-info") for part in parts[:-1]
    )


def _guard(tree: Target, requested: Path, items: list[Target], busy: set[Path]) -> str:
    path = tree.path
    if path is None:
        return ""
    root = path.resolve(strict=True)
    if not (root / ".git").is_file() or root != path:
        return "worktree 路徑已變更"
    if requested.is_relative_to(root) or Path.cwd().resolve().is_relative_to(root):
        return "目前工作目錄或 --repo 在裡面"
    if any(t.path and t != tree and t.path.resolve().is_relative_to(root) for t in items):
        return "含有其他 worktree"
    if any(cwd.is_relative_to(root) for cwd in busy):
        return "herdr 窗格或行程正在使用"
    if ".gitmodules" in os.listdir(root) or any(
        entry.startswith("160000 ") for entry in _git(root, "ls-files", "-s", "-z").split("\0")
    ):
        return "含有 submodule"
    flags = _git(root, "ls-files", "-v", "-z")
    if any(entry[0] == "S" or entry[0].islower() for entry in flags.split("\0") if entry):
        return "索引有 skip-worktree 或 assume-unchanged 標記"
    if _git(root, "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none"):
        return "有未提交或未追蹤的改動"
    ignored = _git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    keep = [name for name in ignored.split("\0") if name and not _cache(name)]
    return "有非快取的 ignored 檔案 " + "、".join(keep[:4]) if keep else ""


def _delete(repo: Path, item: Target) -> None:
    if item.path:
        _git(repo, "worktree", "remove", str(item.path))
        print(f"已刪除 worktree {item.path.as_posix()}  {item.sha}")
    # A ref can become symbolic even without changing its resolved commit.
    if Target(item.branch, item.sha) not in _targets(repo):
        raise RuntimeError("分支已變更或仍有 worktree 使用")
    _git(repo, "update-ref", "--no-deref", "-d", f"refs/heads/{item.branch}", item.sha)
    print(f"已刪除分支 {item.branch}  {item.sha}")


def prune(repo: Path, *, dry_run: bool) -> int:
    if any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")):
        raise RuntimeError("請先清除覆寫 Git 工作目錄或索引的環境變數")
    requested = repo.expanduser().resolve(strict=True)
    main = _trees(requested)[0].path
    assert main is not None
    items, busy = _inventory(main)
    pulls = _github(main)
    candidates = []
    for item in items:
        reason, evidence = _evidence(main, item, pulls)
        reason = reason or _guard(item, requested, items, busy)
        if reason:
            print(f"保留 {item.label}  {reason}")
        else:
            print(f"預計刪除 {item.label}  {evidence}  {item.sha}")
            candidates.append(item)
    if dry_run:
        return 0

    failed = False
    for item in candidates:
        reason, _ = _evidence(main, item, _github(main))
        items, busy = _inventory(main)
        if item not in items:
            reason = "判定後 worktree 或分支已變更"
        reason = reason or _guard(item, requested, items, busy)
        if reason:
            print(f"保留 {item.label}  {reason}")
            continue
        try:
            _delete(main, item)
        except (OSError, RuntimeError) as exc:
            log_error(f"刪除失敗 {item.label}  {exc}")
            failed = True
    return int(failed)
