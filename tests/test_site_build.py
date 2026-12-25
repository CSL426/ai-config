import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_config.safety import reviewed_keys_of
from ai_config.site_build import Source, build


def put(path: Path, text: str = "內容") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


@pytest.fixture
def assets(tmp_path):
    return put(tmp_path / "ui/index.html").parent


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "memory"
    folder.mkdir()
    return folder


def snapshot(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_index_and_search(tmp_path, assets, root):
    out = tmp_path / "out"
    body = "```\r\n# 範例\r\n```\r\n# 標題\r\n**內容**"
    path = "projects/team--repo/journal/筆記.md"
    put(root / path, "---\nname: '別名'\ndescription: >-\n  第一\n  第二\nupdated: bad\ndate: 2024-02-29\n---\n" + body)
    put(root / "handoff/a.md")
    put(root / "journal/session/a.md")
    put(root / "topics/n.md", "---\nname: 別名\n---\n文章")
    put(root / "b.md")
    kb = tmp_path / "kb"
    put(kb / "journal/a.md")
    put(kb / "b.md")
    for ignored in [".hidden.md", ".git/a.md", "sub/tmp/a.md", "logs/a.md", "node_modules/a.md", "n.txt"]:
        put(root / ignored)
    result = build(out, [Source("memory", root), Source("kb", kb)], assets=assets)
    assert result.counts == {"note": 4, "journal": 2, "handoff": 1}
    files = snapshot(out)
    pages = json.loads(files["data/index.json"])["pages"]
    assert [(p["source"], p["group"], p["path"]) for p in pages] == sorted(
        [
            ("memory", "team/repo", path),
            ("memory", "交接", "handoff/a.md"),
            ("memory", "session", "journal/session/a.md"),
            ("memory", "全域", "topics/n.md"),
            ("memory", "全域", "b.md"),
            ("kb", "journal", "journal/a.md"),
            ("kb", "kb", "b.md"),
        ]
    )
    by_path = {p["path"]: p for p in pages}
    assert by_path["topics/n.md"]["title"] == "別名"
    assert by_path["b.md"]["title"] == "b"
    assert by_path["b.md"]["updated"] == datetime.fromtimestamp((root / "b.md").stat().st_mtime).date().isoformat()
    key = hashlib.sha256(f"memory/{path}".encode()).hexdigest()[:16]
    assert by_path[path] == {
        "id": key,
        "name": "別名",
        "title": "標題",
        "summary": "第一 第二",
        "updated": "2024-02-29",
        "path": path,
        "source": "memory",
        "group": "team/repo",
        "kind": "journal",
        "bytes": len(body.encode()),
    }
    assert files[f"data/pages/{key}.md"] == body.encode()
    logs = json.loads(files["data/search-logs.json"])["texts"]
    notes = json.loads(files["data/search-notes.json"])["texts"]
    assert "內容" in logs[key] and "**" not in logs[key] and "第一" not in logs[key]
    assert len(logs) == 3 and len(notes) == 4 and not notes.keys() & logs.keys()


def test_withheld(tmp_path, root, assets):
    out = tmp_path / "out"
    token = "ghp_" + "X9" * 15
    put(root / "a/private.md", f"---\ndescription: {token}\n---\nNEVER")
    (root / "binary.md").write_bytes(b"NONUTF\xff")
    result = build(out, [Source("memory", root)], assets=assets)
    assert result.withheld == ["memory/a/private.md", "memory/binary.md"]
    files = snapshot(out)
    assert json.loads(files["data/index.json"])["withheld"] == 2
    for value in [token, "private", "NEVER", "binary", "NONUTF"]:
        assert value.encode() not in b"".join(files.values())
    put(root / "reviewed.md", f"{token} example")
    put(root / ".secret-reviewed", "\n".join(reviewed_keys_of([p.read_bytes() for p in root.rglob("*.md")])))
    result = build(out, [Source("memory", root), Source("kb", root)], assets=assets)
    assert result.pages == 1 and "kb/reviewed.md" in result.withheld
    assert "memory/a/private.md" in result.withheld


def test_links(tmp_path, root, assets):
    other = put(tmp_path / "outside/a.md")
    try:
        (root / "dir").symlink_to(other.parent, target_is_directory=True)
        (root / "alias.md").symlink_to(other)
    except OSError:
        pytest.skip("無法建立符號連結")
    assert build(tmp_path / "out", [Source("memory", root)], assets=assets).pages == 0
    with pytest.raises(ValueError):
        build(tmp_path / "out", [Source("memory", root / "dir")], assets=assets)
    with pytest.raises(ValueError):
        build(root / "dir" / "out", [Source("memory", root)], assets=assets)


def test_digest(tmp_path, root, assets):
    out = tmp_path / "out"
    src = [Source("memory", root)]
    page = put(root / "a.md")
    first = build(out, src, assets=assets, now=datetime(2020, 1, 1, tzinfo=UTC))
    before = snapshot(out)
    assert build(out, src, assets=assets).digest == first.digest
    assert before != snapshot(out)
    put(assets / "assets/ui.js")
    second = build(out, src, assets=assets)
    assert second.digest != first.digest
    page.unlink()
    assert build(out, src, assets=assets).digest != second.digest
    assert not list((out / "data/pages").iterdir())


def test_failed_replace(tmp_path, root, assets, monkeypatch):
    out = tmp_path / "out"
    src = [Source("memory", root)]
    build(out, src, assets=assets)
    old = snapshot(out)
    put(root / "new.md")
    replace = os.replace

    def fail(source, target):
        if target == out and (source / "data/pages").is_dir() and list((source / "data/pages").iterdir()):
            raise OSError("fault")
        replace(source, target)

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="fault"):
        build(out, src, assets=assets)
    assert snapshot(out) == old


def test_boundaries(tmp_path, root, assets):
    out = put(tmp_path / "other/mine").parent
    for target in [out, root, root / "nested", tmp_path]:
        with pytest.raises(ValueError):
            build(target, [Source("memory", root)], assets=assets)
    assert (out / "mine").exists()
    for ui in [tmp_path / "missing", root]:
        with pytest.raises(ValueError, match=r"index\.html"):
            build(tmp_path / "out", [Source("memory", root)], assets=ui)


def test_assets_cannot_copy_source_verbatim(tmp_path, assets):
    nested = put(assets / "notes/hidden.md").parent
    with pytest.raises(ValueError, match="資源"):
        build(tmp_path / "out", [Source("kb", nested)], assets=assets)


def test_unreadable_file(tmp_path, assets, root, monkeypatch):
    bad = put(root / "blocked.md", "NEVER")
    original = Path.open

    def guarded_open(self, *args, **kwargs):
        if self == bad:
            raise PermissionError
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    out = tmp_path / "out"
    result = build(out, [Source("memory", root)], assets=assets)
    assert result.withheld == ["memory/blocked.md"]
    assert b"blocked" not in b"".join(snapshot(out).values())


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_the_copy_is_closed_to_other_accounts(tmp_path, root, assets):
    (root / "a.md").write_text("# A\n", encoding="utf-8")
    before = os.umask(0o002)
    try:
        build(tmp_path / "out", [Source("memory", root)], assets=assets)
    finally:
        os.umask(before)
    assert (tmp_path / "out").stat().st_mode & 0o077 == 0
