"""Real local git worktrees and pull refs, without a network or a herdr server."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ai_config import (
    codex_archive,
    console,
    messaging,
    pane_agents,
    prune_merged,
)
from ai_config.__main__ import main
from ai_config.subproc import UTF8


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, **UTF8, check=True,
    ).stdout.strip()


def commit(repo, name):
    git(repo, "commit", "--allow-empty", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


class Repo:
    def __init__(self, root):
        self.repo = root / "main repo"
        self.origin = root / "origin.git"
        self.repo.mkdir()
        self.origin.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.origin, "init", "--bare", "-q", "-b", "main")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        (self.repo / ".gitignore").write_text("local/\ndist/\nbuild/\n*.pyc\n.venv/\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        self.base = commit(self.repo, "base")
        self.clean = self.tree("topic")
        self.tip = commit(self.clean, "topic")
        self.merged = []
        self.queries = []
        self.status = "ahead"
        self.base_sha = "b" * 40
        self.gone = set()
        self.remote = "https://github.com/example/project.git"
        self.open = []
        self.failure = ""
        self.merge = commit(self.repo, "squash")
        self.pr("topic", self.tip)
        git(self.origin, "fetch", str(self.repo), "main:refs/heads/main")

    def pr(self, name, sha, base="main"):
        self.merged.append({"number": len(self.merged) + 1, "headRefName": name, "headRefOid": sha,
                            "baseRefName": base, "mergeCommit": {"oid": self.merge}})

    def tree(self, name, tip="main", *, detached=False):
        path = self.repo.parent / name
        flags = ["--detach"] if detached else ["-b", name]
        git(self.repo, "worktree", "add", "-q", *flags, str(path), tip)
        return path

    def branches(self):
        return git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()

    def run(self, *args):
        return main(["agents", "prune-merged", "--repo", str(self.repo), *args])


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    monkeypatch.setattr(console, "_FORCE", False)
    repo = Repo(tmp_path)
    real_run = subprocess.run
    real_which = shutil.which

    def run(argv, **kwargs):
        if argv[0] == "git" and list(argv[-3:]) == ["remote", "get-url", "origin"]:
            return subprocess.CompletedProcess(argv, 0, repo.remote, "")
        if Path(argv[0]).stem != "gh":
            return real_run(argv, **kwargs)
        argv = list(argv)
        repo.queries.append(argv)
        if argv[1] == "api":
            assert argv[2:4] == ["--hostname", "github.com"]
            if argv[4].startswith("repos/example/project/git/ref/heads/"):
                assert "/" not in argv[4].split("/git/ref/heads/")[1]
                if argv[4].rsplit("/", 1)[1] in repo.gone:
                    return subprocess.CompletedProcess(argv, 1, "", "gh: Not Found (HTTP 404)")
                data = {"object": {"sha": repo.base_sha}}
            else:
                assert argv[4] == f"repos/example/project/compare/{repo.merge}...{repo.base_sha}"
                if repo.failure == "compare":
                    return subprocess.CompletedProcess(argv, 1, "", "offline")
                if repo.failure == "collected":
                    return subprocess.CompletedProcess(argv, 1, "", "gh: Not Found (HTTP 404)")
                data = {"status": repo.status}
        elif argv[1:3] == ["repo", "view"]:
            data = {"defaultBranchRef": {"name": "main"}}
        else:
            assert argv[1:3] == ["pr", "list"]
            state = argv[argv.index("--state") + 1]
            assert state in {"merged", "open"}
            if state == repo.failure:
                return subprocess.CompletedProcess(argv, 1, "", "offline")
            data = repo.merged if state == "merged" else repo.open
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.delenv("HERDR_SESSION", raising=False)
    monkeypatch.delenv("HERDR_SOCKET_PATH", raising=False)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(codex_archive, "_herdr_binary", lambda: None)
    monkeypatch.setattr(messaging, "_herdr", lambda *a, **kw: {"sessions": []})
    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr(pane_agents, "PROC_ROOT", proc)
    monkeypatch.setattr(shutil, "which", lambda name: name if name == "herdr" else real_which(name))
    return repo


def test_preview_and_squash(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo.repo)
    git(repo.repo, "branch", "standalone", repo.tip)
    repo.pr("standalone", repo.tip)
    detached = repo.tree("detached", repo.tip, detached=True)
    before = repo.branches()
    assert main(["agents", "prune-merged"]) == 0
    assert repo.clean.exists() and detached.exists() and repo.branches() == before
    assert "預計刪除" in capsys.readouterr().out
    assert repo.run("--yes") == 0
    assert not repo.clean.exists() and detached.exists()
    assert repo.branches() == ["main"]
    assert repo.tip in capsys.readouterr().out


@pytest.fixture
def sha256(monkeypatch):
    # Asked for before `repo`, so every repository it creates uses the format Git 3.0 makes the default.
    monkeypatch.setenv("GIT_DEFAULT_HASH", "sha256")


def test_sha256_repository(sha256, repo, capsys):
    assert len(repo.tip) == 64
    assert repo.run("--yes") == 0
    assert not repo.clean.exists() and repo.branches() == ["main"]
    assert repo.tip in capsys.readouterr().out


@pytest.mark.parametrize("oid", ["a" * 39, "a" * 41, "a" * 63, "a" * 65, "A" * 40, "a" * 40 + "\n"])
@pytest.mark.parametrize("field", ["head", "merge"])
def test_an_id_of_any_other_length_deletes_nothing(repo, oid, field):
    if field == "head":
        repo.merged[0]["headRefOid"] = oid
    else:
        repo.merged[0]["mergeCommit"] = {"oid": oid}
    assert repo.run("--yes") == 1
    assert repo.clean.exists() and "topic" in repo.branches()


def test_integration_missing_head_and_wrong_base(repo):
    git(repo.repo, "branch", "fresh", repo.base)
    other = repo.tree("other")
    other_tip = commit(other, "other")
    repo.merged.clear()
    repo.pr("other", other_tip, "release")
    upstream = repo.repo.parent / "integration"
    git(repo.repo, "clone", "-q", "--no-local", "-b", "topic", str(repo.repo), str(upstream))
    integrated = commit(upstream, "integration")
    git(repo.origin, "fetch", str(upstream), "HEAD:refs/pull/2/head")
    repo.pr("topic", integrated)
    assert repo.run("--yes") == 0
    assert repo.branches() == ["fresh", "main", "other", "topic"]
    assert repo.clean.exists() and other.exists()
    assert not git(repo.repo, "for-each-ref", "refs/pull/")


def test_protected_worktrees(repo, monkeypatch, capsys):
    tip = repo.tip
    trees = {name: repo.tree(name, tip) for name in [
        "modified", "untracked", "private", "pane", "locked", "openhead", "base", "cached", "advanced",
    ]}
    for name in trees:
        repo.pr(name, tip)
    (trees["modified"] / ".gitignore").write_text("edit", encoding="utf-8")
    (trees["untracked"] / "new").touch()
    for name in ("private", "cached"):
        folder = trees[name] / ("local" if name == "private" else ".venv")
        folder.mkdir()
        (folder / "notes.txt").touch()
    commit(trees["advanced"], "new work")
    git(repo.repo, "worktree", "lock", str(trees["locked"]))
    monkeypatch.setattr(codex_archive, "_panes", lambda: [
        {"pane_id": "w9:p1", "foreground_cwd": str(trees["pane"] / "sub")},
    ])
    repo.open = [{"headRefName": "openhead", "headRefOid": repo.base, "baseRefName": "base"}]
    monkeypatch.chdir(repo.clean)
    assert main(["agents", "prune-merged", "--yes"]) == 0
    assert "local/notes.txt" in capsys.readouterr().out
    assert repo.clean.exists() and not trees["cached"].exists()
    assert set(repo.branches()) == {"main", "topic", *trees} - {"cached"}
    assert all(path.exists() for name, path in trees.items() if name != "cached")


def test_main_checkout_and_default_branch(repo):
    git(repo.repo, "switch", "-c", "primary", repo.tip)
    repo.pr("primary", repo.tip)
    repo.pr("main", repo.merge)
    assert repo.run("--yes") == 0
    assert repo.repo.exists() and repo.branches() == ["main", "primary"]


@pytest.mark.parametrize("failure", ["open", "merged", "compare", "herdr"])
def test_failure_before_any_deletion(repo, monkeypatch, failure, capsys):
    repo.failure = failure
    git(repo.repo, "branch", "also", repo.tip)
    repo.pr("also", repo.tip)
    if failure == "herdr":
        def broken():
            raise RuntimeError("pane error")
        monkeypatch.setattr(codex_archive, "_panes", broken)
    before = repo.branches()
    assert repo.run("--yes") != 0
    assert "Usage:" not in capsys.readouterr().err
    assert repo.clean.exists() and repo.branches() == before


def test_ref_moved_during_removal(repo, monkeypatch):
    original = prune_merged._git

    def moved(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if args[:2] != ("worktree", "remove"):
            return result
        assert path == repo.repo
        git(repo.repo, "update-ref", "refs/heads/topic", repo.base)
        return result

    monkeypatch.setattr(prune_merged, "_git", moved)
    assert repo.run("--yes") != 0
    assert not repo.clean.exists()
    assert git(repo.repo, "rev-parse", "topic") == repo.base


def test_failed_removal_keeps_branch(repo, monkeypatch, capsys):
    original = prune_merged._git

    def failed(path, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            raise RuntimeError("cannot remove")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(prune_merged, "_git", failed)
    assert repo.run("--yes") != 0
    assert "cannot remove" in capsys.readouterr().err
    assert repo.clean.exists() and "topic" in repo.branches()


@pytest.mark.parametrize("flag", ["--force", "-f", "-y", ""])
def test_only_explicit_yes_can_delete(repo, flag):
    console.set_force(True)
    result = repo.run(*([flag] if flag else []))
    assert result == (1 if flag else 0)
    assert repo.clean.exists() and "topic" in repo.branches()


def test_ignored_file_arriving_after_preview_keeps_tree(repo, monkeypatch):
    guard = prune_merged._guard

    def create_secret(item, *args):
        reason = guard(item, *args)
        if item.path == repo.clean and not reason:
            (item.path / "local").mkdir()
            (item.path / "local" / "notes").touch()
        return reason

    monkeypatch.setattr(prune_merged, "_guard", create_secret)
    assert repo.run("--yes") == 0
    assert repo.clean.exists() and "topic" in repo.branches()


def test_branch_replaced_by_symbolic_ref(repo, monkeypatch):
    original = prune_merged._git
    git(repo.repo, "branch", "reserved", repo.tip)
    repo.open = [{"headRefName": "reserved", "headRefOid": repo.base, "baseRefName": "main"}]

    def replace(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if args[:2] != ("worktree", "remove"):
            return result
        git(repo.repo, "symbolic-ref", "refs/heads/topic", "refs/heads/reserved")
        return result

    monkeypatch.setattr(prune_merged, "_git", replace)
    assert repo.run("--yes") != 0
    assert "reserved" in repo.branches()


def test_malformed_open_pr_aborts(repo):
    repo.open = [{"headRefName": 7, "headRefOid": repo.base, "baseRefName": "main"}]
    assert repo.run("--yes") != 0
    assert repo.clean.exists() and "topic" in repo.branches()


def test_herdr_absent_and_gh_missing(repo, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with monkeypatch.context() as scoped:
        original = subprocess.run

        def missing(argv, **kwargs):
            if argv[0] == "gh":
                raise FileNotFoundError("gh")
            return original(argv, **kwargs)

        scoped.setattr(subprocess, "run", missing)
        assert repo.run("--yes") != 0
        assert repo.clean.exists() and "topic" in repo.branches()
    assert repo.run("--yes") == 0
    assert not repo.clean.exists()


@pytest.mark.parametrize("name", ["dev", "develop"])
@pytest.mark.parametrize("checkout", [True, False])
def test_long_lived_pr_head_survives_merge_to_main(repo, name, checkout):
    tree = repo.tree(name, repo.tip)
    repo.pr(name, repo.tip)
    if not checkout:
        git(repo.repo, "worktree", "remove", str(tree))
    assert repo.run("--yes") == 0
    assert name in repo.branches() and tree.exists() == checkout


@pytest.mark.parametrize("name", ["dev", "develop"])
def test_squash_into_integration_branch_and_fresh_branch(repo, name):
    tree = repo.tree(name)
    base = commit(tree, "not yet on main")
    git(repo.repo, "branch", "fresh", base)
    extra = repo.tree("feature", base)
    feature = commit(extra, "work on dev")
    commit(tree, "squash into dev")
    git(repo.origin, "fetch", str(repo.repo), f"{name}:refs/heads/{name}")
    repo.merged.clear()
    repo.pr("feature", feature, name)
    repo.pr("topic", repo.tip, "feature")
    assert repo.run("--yes") == 0
    assert tree.exists() and repo.clean.exists() and not extra.exists()
    assert set(repo.branches()) == {"main", "fresh", "topic", name}


def test_develop_is_a_pr_base_even_without_tracking_ref(repo):
    repo.merged[0]["baseRefName"] = "develop"
    assert repo.run("--yes") == 0
    assert not repo.clean.exists() and "topic" not in repo.branches()


def test_fresh_branch_and_detached_at_merged_dev_tip(repo):
    repo.merged[0]["headRefName"] = "dev"
    git(repo.repo, "branch", "fresh", repo.tip)
    detached = repo.tree("review", repo.tip, detached=True)
    assert repo.run("--yes") == 0
    assert detached.exists() and repo.clean.exists() and "fresh" in repo.branches()


@pytest.mark.parametrize("marker", ["rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD",
                                    "REVERT_HEAD", "BISECT_LOG", "BISECT_START", "sequencer"])
def test_operation_anywhere_aborts(repo, marker):
    other = repo.tree("unrelated")
    directory = Path(git(other, "rev-parse", "--absolute-git-dir"))
    if marker.startswith("rebase") or marker == "sequencer":
        (directory / marker).mkdir()
    else:
        (directory / marker).write_text(repo.base + "\n", encoding="utf-8")
    assert repo.run("--yes") != 0
    assert repo.clean.exists() and "topic" in repo.branches()


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_hidden_index_edits(repo, flag):
    git(repo.clean, "update-index", flag, ".gitignore")
    (repo.clean / ".gitignore").write_text("hidden edit", encoding="utf-8")
    assert not git(repo.clean, "status", "--porcelain")
    assert repo.run("--yes") == 0
    assert (repo.clean / ".gitignore").read_text(encoding="utf-8") == "hidden edit"


def test_reverted_ancestor_is_not_evidence(repo):
    work = repo.clean / "wip"
    work.touch()
    git(repo.clean, "add", "wip")
    wip = commit(repo.clean, "wip")
    saved = repo.tree("saved", wip)
    git(repo.clean, "revert", "--no-edit", wip)
    repo.merged.clear()
    repo.pr("topic", git(repo.clean, "rev-parse", "HEAD"))
    assert repo.run("--yes") == 0
    assert (saved / "wip").exists() and not repo.clean.exists()


@pytest.mark.parametrize("status", ["behind", "diverged"])
def test_rolled_back_merge(repo, status):
    repo.status = status
    assert repo.run("--yes") == 0
    assert repo.clean.exists()


def test_nested_locked_worktree(repo):
    nested = repo.clean / ".venv" / "locked"
    git(repo.repo, "worktree", "add", "-b", "inner", str(nested))
    git(repo.repo, "worktree", "lock", str(nested))
    assert repo.run("--yes") == 0
    assert nested.exists() and repo.clean.exists()


def test_open_pr_oid_protects_alias(repo):
    repo.open = [{"headRefName": "promotion", "headRefOid": repo.tip, "baseRefName": "main"}]
    assert repo.run("--yes") == 0
    assert repo.clean.exists()


@pytest.mark.parametrize("case", ["second", "no-command", "shell", "agent"])
def test_session_inventory(repo, monkeypatch, case):
    def query(*args, socket_path=""):
        if args[0] == "session":
            return {"sessions": [{"running": True, "socket_path": name} for name in ("one", "two")]}
        pane = {"pane_id": "w2:p1", "cwd": str(repo.clean) if case == "second" else "relative"}
        if case == "agent":
            pane["agent"] = "codex"
        return {"result": {"panes": [pane] if socket_path == "two" else []}}

    monkeypatch.setattr(messaging, "_herdr", query)
    if case == "no-command":
        monkeypatch.setenv("HERDR_PANE_ID", "w2:p1")
        monkeypatch.setattr(shutil, "which", lambda _: None)
    assert repo.run("--yes") == (0 if case == "second" else 1)
    assert repo.clean.exists()


def test_preview_is_read_only(repo):
    git(repo.repo, "branch", "new", repo.base)
    upstream = repo.repo.parent / "other"
    git(repo.repo, "clone", "-q", "--no-local", str(repo.repo), str(upstream))
    oid = commit(upstream, "remote only")
    git(repo.origin, "fetch", str(upstream), "HEAD:refs/pull/2/head")
    repo.pr("remote", oid)

    def snapshot():
        index = Path(git(repo.clean, "rev-parse", "--absolute-git-dir")) / "index"
        return (git(repo.repo, "show-ref"), git(repo.repo, "cat-file", "--batch-all-objects", "--batch-check"),
                index.read_bytes(), index.stat().st_mtime_ns)

    before = snapshot()
    assert repo.run() == 0
    assert snapshot() == before


def test_host_pinned_and_compare_verified(repo, monkeypatch):
    monkeypatch.setenv("GH_HOST", "other.example.invalid")
    repo.status = "identical"
    assert repo.run("--yes") == 0
    assert not repo.clean.exists()
    assert all("github.com/example/project" in q for q in repo.queries if q[1] != "api")
    assert any(q[-1].endswith("/git/ref/heads/main") for q in repo.queries)
    assert any(q[-1].endswith(f"...{repo.base_sha}") for q in repo.queries)


def test_explicit_linked_repo_argument(repo):
    assert main(["agents", "prune-merged", "--repo", str(repo.clean), "--yes"]) == 0
    assert repo.clean.exists()


@pytest.mark.parametrize("kind", ["build", "dist", "nested", "modules", "gitlink"])
def test_sensitive_ignored_or_submodule_files(repo, kind):
    if kind == "modules":
        (repo.clean / ".gitmodules").touch()
        repo.merged[0]["headRefOid"] = git_commit_modules(repo.clean)
    elif kind == "gitlink":
        (repo.clean / "sub").mkdir()
        git(repo.clean / "sub", "init", "-q")
        commit(repo.clean / "sub", "inner")
        git(repo.clean, "add", "sub")
        repo.merged[0]["headRefOid"] = commit(repo.clean, "gitlink")
    elif kind == "nested":
        folder = repo.clean / ".venv" / "repo"
        folder.mkdir(parents=True)
        git(folder, "init", "-q")
    else:
        folder = repo.clean / kind
        folder.mkdir()
        (folder / "notes").touch()
    assert repo.run("--yes") == 0
    assert repo.clean.exists()


def git_commit_modules(path):
    git(path, "add", ".gitmodules")
    return commit(path, "modules")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux /proc")
@pytest.mark.parametrize("case", ["busy", "denied", "unreadable"])
def test_proc_inventory(repo, case, monkeypatch):
    root = pane_agents.PROC_ROOT
    (root / "123").mkdir()
    if case == "busy":
        (root / "123/cwd").symlink_to(repo.clean, target_is_directory=True)
    elif case == "denied":
        root.rename(root.with_name("offline"))
    else:
        original = os.readlink

        def unreadable(path, **kwargs):
            if Path(path) == root / "123/cwd":
                raise PermissionError
            return original(path, **kwargs)

        monkeypatch.setattr(os, "readlink", unreadable)
    assert repo.run("--yes") == (1 if case == "denied" else 0)
    assert repo.clean.exists() == (case != "unreadable")


def test_enterprise_ssh_origin_aborts(repo):
    repo.remote = "git@github.corp.invalid:example/project.git"
    assert repo.run("--yes") != 0
    assert repo.clean.exists() and not repo.queries


@pytest.mark.parametrize("change", ["operation", "pane", "open"])
def test_recheck_before_removal(repo, monkeypatch, change):
    guard = prune_merged._guard

    def changed(item, *args):
        reason = guard(item, *args)
        if item.path == repo.clean and not reason:
            if change == "operation":
                (repo.repo / ".git" / "MERGE_HEAD").touch()
            elif change == "pane":
                monkeypatch.setattr(codex_archive, "_panes", lambda: [{"cwd": str(repo.clean)}])
            else:
                repo.open = [{"headRefName": "alias", "headRefOid": repo.tip, "baseRefName": "main"}]
        return reason

    monkeypatch.setattr(prune_merged, "_guard", changed)
    assert repo.run("--yes") == (1 if change == "operation" else 0)
    assert repo.clean.exists() and "topic" in repo.branches()


@pytest.mark.parametrize("host", ["github.com", "github.corp.invalid"])
def test_ssh_alias_requires_verified_hostname(repo, monkeypatch, host):
    repo.remote = "git@github-example:example/project.git"
    original = subprocess.run

    def resolve(argv, **kwargs):
        if argv[0] == "ssh":
            assert argv[1:] == ("-G", "github-example")
            return subprocess.CompletedProcess(argv, 0, f"hostname {host}\n", "")
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", resolve)
    assert repo.run("--yes") == (0 if host == "github.com" else 1)
    assert repo.clean.exists() == (host != "github.com")


def test_deleted_base_keeps_only_that_item(repo, capsys):
    other = repo.tree("other", repo.tip)
    repo.pr("other", repo.tip, "develop")
    repo.gone.add("develop")
    assert repo.run("--yes") == 0
    assert other.exists() and not repo.clean.exists()
    assert "遠端查不到" in capsys.readouterr().out


def test_unknown_merge_commit_is_kept(repo):
    repo.failure = "collected"
    assert repo.run("--yes") == 0
    assert repo.clean.exists() and "topic" in repo.branches()


@pytest.mark.parametrize("value", ["relative/dir", 7])
def test_unusable_foreground_cwd_aborts(repo, monkeypatch, value):
    monkeypatch.setattr(codex_archive, "_panes", lambda: [
        {"pane_id": "w9:p1", "cwd": str(repo.repo), "foreground_cwd": value},
    ])
    assert repo.run("--yes") != 0
    assert repo.clean.exists()


def test_stray_file_among_worktree_records(repo):
    (repo.repo / ".git" / "worktrees" / ".DS_Store").write_bytes(b"x")
    assert repo.run("--yes") == 0
    assert not repo.clean.exists()


@pytest.mark.parametrize("remote", [
    "https://someone@github.com/example/project.git",
    "https://github.com:443/example/project",
    "ssh://git@ssh.github.com:443/example/project.git",
    "git@work-github:example/project.git",
])
def test_other_github_origin_forms(repo, monkeypatch, remote):
    repo.remote = remote
    fake = subprocess.run

    def run(argv, **kwargs):
        if list(argv[:2]) == ["ssh", "-G"]:
            return subprocess.CompletedProcess(argv, 0, "hostname ssh.github.com\n", "")
        return fake(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    assert repo.run("--yes") == 0
    assert not repo.clean.exists()


@pytest.mark.parametrize("remote", [
    "https://github.com.example.invalid/example/project.git",
    "https://example.invalid@evil.invalid/example/project.git",
    "git@-oProxyCommand=x:example/project.git",
])
def test_lookalike_origin_aborts(repo, remote):
    repo.remote = remote
    assert repo.run("--yes") != 0
    assert repo.clean.exists()


def test_ssh_github_com_is_verified_too(repo, monkeypatch):
    repo.remote = "git@github.com:example/project.git"
    original = subprocess.run

    def resolve(argv, **kwargs):
        if argv[0] == "ssh":
            return subprocess.CompletedProcess(argv, 0, "hostname github.corp.invalid\n", "")
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", resolve)
    assert repo.run("--yes") != 0
    assert repo.clean.exists() and not repo.queries


@pytest.mark.parametrize("program", ["git", "gh"])
def test_stalled_command_times_out_without_deleting(repo, monkeypatch, program):
    original = subprocess.run
    seen = []

    def stall(argv, **kwargs):
        if Path(argv[0]).stem == program and (argv[1] == "pr" or "status" in argv):
            seen.append(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 0)
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", stall)
    assert repo.run("--yes") == 1
    assert seen and all(isinstance(value, int) and value > 0 for value in seen)
    assert repo.clean.exists() and "topic" in repo.branches()


def test_slash_named_base_is_one_path_segment(repo):
    repo.merged[0]["baseRefName"] = "release/main"
    assert repo.run("--yes") == 0
    assert repo.clean.exists()
