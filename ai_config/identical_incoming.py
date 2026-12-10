"""Step aside local edits that the incoming commits already contain.

Two machines often make the same change on their own: each archives the
same stale handoff, or writes the same file. The second one to sync then
has an unsaved copy in the way of the identical incoming one, git refuses
the fast-forward or rebase, and the advice to push first cannot work on a
branch that is behind: a deadlock nobody caused. A local edit whose result
is already what the remote brings loses nothing by stepping aside, and is
put back if the merge fails anyway.

Bytes are compared directly, with CRLF allowed to stand for LF (a Windows
checkout of an LF blob). `git hash-object --path` would normalize the same
way but also runs any clean filter configured for the path, and the path
comes from the remote.
"""

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeGuard


def _git(root: Path, *args: str) -> "subprocess.CompletedProcess[bytes] | None":
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, check=False, timeout=60,
            # 路徑來自遠端:當成字面路徑,不讓 * ? [ 變成萬用字元波及別的檔案
            env={**os.environ, "GIT_LITERAL_PATHSPECS": "1", "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _ok(result: "subprocess.CompletedProcess[bytes] | None") -> "TypeGuard[subprocess.CompletedProcess[bytes]]":
    return result is not None and result.returncode == 0


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


@dataclass
class _Step:
    action: str  # remove | restore-deleted | restore-modified
    path: str
    content: bytes = b""
    mode: int = 0
    # checkout 實際寫出的內容;None 表示還沒動手(或動手前就被打斷)
    left: "bytes | None" = None


@dataclass
class StepAside:
    """What was moved out of the way, and how to put it back."""

    root: Path
    steps: list = field(default_factory=list)

    @property
    def paths(self) -> list:
        return [step.path for step in self.steps]

    def undo(self) -> None:
        """The merge failed after all: leave the worktree as it was found.

        Only a path still in the state the move left is put back, compared
        byte for byte with what the move wrote: a note saved there since (or
        one interrupted before its move) is newer than what was set aside and
        stays as it is (review, 2026-12-10).
        """
        for step in reversed(self.steps):
            target = self.root / step.path
            try:
                if step.action == "remove":
                    if target.exists() or target.is_symlink():
                        continue
                elif step.left is None:
                    # 還沒記下 checkout 寫了什麼:檔案不見了(git 先刪再寫,寫到一半失敗),
                    # 或內容已經是 HEAD 的(寫完就被打斷),都是這次動的手
                    now = _current(target)
                    if step.action == "restore-modified" and now is not None and (
                        now == step.content or not _equals_head(self.root, step.path)
                    ):
                        continue
                elif _current(target) != step.left:
                    continue  # 之後又被存過:比挪開的版本新
                if step.action == "restore-deleted":
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(step.content)
                    os.chmod(target, step.mode)
            except OSError:
                continue
        self.steps = []


def _equals_head(root: Path, path: str) -> bool:
    """Whether the worktree file is HEAD's version as git stores it (a checkout that was not recorded)."""
    stored = _git(root, "hash-object", f"--path={path}", "--", path)
    committed = _git(root, "rev-parse", "--verify", f"HEAD:{path}")
    return _ok(stored) and _ok(committed) and stored.stdout.strip() == committed.stdout.strip()


def _current(target: Path) -> "bytes | None":
    if target.is_symlink() or not target.is_file():
        return None
    try:
        return target.read_bytes()
    except OSError:
        return None


def _incoming_entry(root: Path, upstream: str, path: str) -> "tuple[int, bytes] | None":
    """The incoming file's mode and content, if it is a plain or executable file."""
    listed = _git(root, "ls-tree", "-z", upstream, "--", path)
    if not _ok(listed):
        return None
    for record in listed.stdout.split(b"\0"):
        meta, _, name = record.partition(b"\t")
        parts = meta.split()
        if _text(name) != path or len(parts) != 3 or parts[1] != b"blob":
            continue
        if parts[0] not in (b"100644", b"100755"):
            return None  # symlink 或 submodule 不比
        blob = _git(root, "cat-file", "blob", _text(parts[2]))
        return (int(parts[0], 8), blob.stdout) if _ok(blob) else None
    return None


def _matches(root: Path, path: str, entry: "tuple[int, bytes] | None") -> "_Step | None":
    target = root / path
    if entry is None or target.is_symlink() or not target.is_file():
        return None
    mode, blob = entry
    try:
        stat = target.stat()
        content = target.read_bytes()
    except OSError:
        return None  # 讀不到就當成不一樣:寧可不動它,也不能讓 pull 崩掉
    # Windows 沒有可執行位元,git 也不記;其他平台位元不同就不算一樣
    if os.name != "nt" and bool(stat.st_mode & 0o111) != bool(mode & 0o111):
        return None
    if content != blob and content.replace(b"\r\n", b"\n") != blob:
        return None
    return _Step("", path, content, stat.st_mode & 0o7777)


def _plan(root: Path, upstream: str) -> "list[_Step] | None":
    base = _git(root, "merge-base", "HEAD", upstream)
    if not _ok(base):
        return None
    # 只看遠端自己改了什麼:從分岔點比,本機已 commit 的改動不會被當成遠端的
    incoming = _git(root, "diff", "--name-status", "--no-renames", "-z", _text(base.stdout).strip(), upstream)
    status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if not _ok(incoming) or not _ok(status):
        return None
    fields = [_text(part) for part in incoming.stdout.split(b"\0")]
    # 結尾的 \0 會多切出一個空欄位,兩邊長度不一定相等
    remote = {path: kind for kind, path in zip(fields[0::2], fields[1::2], strict=False) if path}
    steps = []
    entries = iter(_text(status.stdout).split("\0"))
    for entry in entries:
        code, path = entry[:2], entry[3:]
        if code[:1] in ("R", "C"):
            next(entries, None)  # 已暫存的改名多帶一欄原路徑
        kind = remote.get(path)
        if not path or kind is None:
            continue  # 遠端沒碰的檔案擋不住合併
        if code == " D" and kind == "D":
            steps.append(_Step("restore-deleted", path))
            continue
        action = {("??", "A"): "remove", (" M", "M"): "restore-modified"}.get((code, kind))
        step = _matches(root, path, _incoming_entry(root, upstream, path)) if action else None
        if action is None or step is None:
            # 有一個真的不同,合併照樣會被擋;這時什麼都不碰,工作區維持原樣
            return None
        step.action = action
        steps.append(step)
    return steps


def step_aside_identical(root: Path, upstream: str) -> StepAside:
    """Move unsaved edits the incoming commit makes identically out of the way.

    `upstream` must be a commit id, the same one the caller then merges:
    resolving `@{upstream}` again later could see a newer fetch than the
    one compared here. Only unstaged edits to paths the remote changed are
    considered. An untracked file the remote adds with the same content is
    removed, a tracked file the remote also deletes is restored so the merge
    deletes it, and a modification the remote makes identically is restored
    so the merge writes it. If any local edit to such a path differs, or a
    file changes between the check and the move, nothing is touched.
    """
    done = StepAside(root)
    steps = _plan(root, upstream)
    if not steps:
        return done
    try:
        for step in steps:
            target = root / step.path
            if step.action != "restore-deleted" and target.read_bytes() != step.content:
                done.undo()  # 比對之後又被改過
                return done
            # 先記下再動手:動到一半被 Ctrl-C 打斷,undo 也知道要放回這一份
            done.steps.append(step)
            if step.action == "remove":
                target.unlink()
            elif not _ok(_git(root, "checkout", "--", step.path)):
                done.undo()
                return done
            else:
                # 記下 checkout 寫出的位元組:git 的換行規則會讓雜湊比對失準,直接比內容
                step.left = _current(target)
    except OSError:
        done.undo()
        return done
    except BaseException:
        done.undo()
        raise
    return done


def ignored_files_overwritten(root: Path, upstream: str) -> "list[str] | None":
    """Ignored local files a fast-forward to `upstream` would replace or delete.

    git's fast-forward overwrites an ignored file without a word, and also
    removes one where the incoming commit puts a directory, or the files
    under an ignored directory where it puts a file (review, 2026-12-10).
    Any ignored path the incoming commit writes counts, even with the same
    text: the merge runs with --no-overwrite-ignore and git refuses it
    anyway, and a CRLF copy or a tighter mode would be rewritten. None: git
    could not say.
    """
    ignored = _git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard")
    incoming = _git(root, "diff", "-z", "--name-only", "--no-renames", "HEAD", upstream)
    if not _ok(ignored) or not _ok(incoming):
        return None
    changed = {_text(path) for path in incoming.stdout.split(b"\0") if path}
    # 遠端要放檔案的位置的上層目錄:本機在那裡有被忽略的檔案,目錄會被換成檔案或反過來
    parents = {"/".join(path.split("/")[:depth]) for path in changed for depth in range(1, path.count("/") + 1)}
    lost = []
    for listed in sorted(_text(item) for item in ignored.stdout.split(b"\0") if item):
        # 裡面有自己 .git 的被忽略目錄,ls-files 只列 `dir/` 一筆,不往下列
        directory = listed.endswith("/")
        path = listed.rstrip("/")
        ancestors = {"/".join(path.split("/")[:depth]) for depth in range(1, path.count("/") + 1)}
        collides = path in parents or bool(ancestors & changed) or (directory and path in changed)
        replaced = not directory and path in changed
        if collides or replaced:
            lost.append(path)
    return lost


def printable(path: str) -> str:
    """A path safe to print: control characters from a remote name are escaped."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in path)
