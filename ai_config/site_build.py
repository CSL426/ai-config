"""Build a static notes bundle without changing the source trees."""

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .safety import (
    carries_unreviewed_secret,
    is_reparse_point,
    reviewed_keys,
)


@dataclass(frozen=True)
class Source:
    label: str
    root: Path


@dataclass(frozen=True)
class BuildResult:
    pages: int
    counts: dict[str, int]
    withheld: list[str]
    digest: str


def _plain(path: Path) -> Path:
    path = path.absolute()
    for part in (*reversed(path.parents), path):
        if is_reparse_point(part):
            raise ValueError(f"不可使用連結或重新分析點：{part}")
    return path.resolve()


def _check_out(out: Path) -> None:
    if is_reparse_point(out) or (out.exists() and not out.is_dir()):
        raise ValueError("輸出位置必須是一般資料夾")
    if out.exists() and any(out.iterdir()):
        marker = out / "data/index.json"
        if is_reparse_point(marker.parent) or is_reparse_point(marker) or not marker.is_file():
            raise ValueError("輸出資料夾非空且缺少網站的 data/index.json，拒絕覆蓋")


def _files(root: Path, *, notes: bool) -> Iterator[Path]:
    def visit(folder: Path) -> Iterator[Path]:
        for path in sorted(folder.iterdir()):
            if notes and (path.name.startswith(".") or path.name in {"tmp", "logs", "node_modules"}):
                continue
            if is_reparse_point(path):
                if notes:
                    continue
                raise ValueError("網站資源不可包含連結")
            if path.is_dir():
                if not path.resolve(strict=True).is_relative_to(root):
                    raise ValueError("資料夾超出來源範圍")
                yield from visit(path)
            elif not notes or path.suffix.lower() == ".md":
                yield path

    yield from visit(root)


def _read(root: Path, path: Path) -> tuple[bytes, float]:
    # 比對開啟前後的檔案身分，避免檢查後換成指向外部的連結。
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or is_reparse_point(path) or not path.resolve(strict=True).is_relative_to(root):
        raise OSError("檔案不在來源範圍內")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise OSError("讀取時檔案已被替換")
        return stream.read(), info.st_mtime


def _classify(label: str, relative: Path) -> tuple[str, str]:
    dirs = relative.parts[:-1]
    if label != "memory":
        return "note", dirs[0] if dirs else label
    if dirs and dirs[0] == "handoff":
        return "handoff", "交接"
    group = "全域"
    if len(dirs) >= 2:
        if dirs[0] == "projects":
            group = dirs[1].replace("--", "/")
        elif dirs[0] == "journal":
            group = dirs[1]
    return ("journal" if "journal" in dirs else "note"), group


def _split(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip() != "---":
        return {}, text
    fields: dict[str, str] = {}
    for i, line in enumerate(lines[1:], 1):
        if line.rstrip() == "---":
            return fields, "".join(lines[i + 1 :])
        key, sep, value = line.partition(":")
        if not sep or key not in {"name", "description", "updated", "date"}:
            continue
        value = value.strip()
        if value in {"|", "|-", ">", ">-"}:
            block = []
            for j in range(i + 1, len(lines)):
                if not lines[j].startswith((" ", "\t")):
                    break
                block.append(lines[j].strip())
            value = (" " if value.startswith(">") else "\n").join(block)
        elif len(value) >= 2 and value[0] in "'\"" and value[0] == value[-1]:
            value = value[1:-1].replace("''", "'")
        fields[key] = value
    return {}, text


def _updated(meta: dict[str, str], mtime: float) -> str:
    for key in ("updated", "date"):
        try:
            return datetime.fromisoformat(meta.get(key, "")).date().isoformat()
        except ValueError:
            continue
    return datetime.fromtimestamp(mtime).date().isoformat()


def _search(body: str) -> tuple[str, str]:
    title = ""
    fence = ""
    plain = []
    for raw_line in body.splitlines():
        line = raw_line
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            if not fence:
                fence = marker[1]
                continue
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
                continue
        if not fence:
            heading = re.match(r"^ {0,3}#[ \t]+(.+)", line)
            if not title and heading:
                title = re.sub(r"\s+#+$", "", heading[1]).strip()
            line = re.sub(r"^ {0,3}(?:#{1,6}|>|[-*+])\s+", "", line)
            line = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", line)
            line = line.replace("**", "").replace("`", "").replace("~~", "")
        plain.append(line)
    return title, "\n".join(plain)


def _json(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _render(stage: Path, sources: list[Source], assets: Path, now: datetime) -> BuildResult:
    for asset in _files(assets, notes=False):
        target = stage / asset.relative_to(assets)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_read(assets, asset)[0])
    data = stage / "data"
    data.mkdir()
    (data / "pages").mkdir()
    pages = []
    counts = {"note": 0, "handoff": 0, "journal": 0}
    withheld = []
    notes: dict[str, str] = {}
    logs: dict[str, str] = {}
    for src in sources:
        root = src.root
        reviewed = reviewed_keys(root.parent) if src.label == "memory" and root.name == "memory" else frozenset()
        for path in _files(root, notes=True):
            relative = path.relative_to(root)
            key = f"{src.label}/{relative.as_posix()}"
            try:
                raw, mtime = _read(root, path)
                text = raw.decode("utf-8-sig")
                encoded = key.encode()
            except (OSError, UnicodeError):
                withheld.append(key)
                continue
            if carries_unreviewed_secret(raw, reviewed) or carries_unreviewed_secret(encoded, frozenset()):
                withheld.append(key)
                continue
            page_id = hashlib.sha256(encoded).hexdigest()[:16]
            if page_id in notes or page_id in logs:
                raise ValueError("頁面識別碼重複，請檢查來源標籤")
            kind, group = _classify(src.label, relative)
            meta, body = _split(text)
            title, plain = _search(body)
            name = meta.get("name") or path.stem
            size = (data / "pages" / f"{page_id}.md").write_bytes(body.encode())
            pages.append(
                {
                    "id": page_id,
                    "source": src.label,
                    "path": relative.as_posix(),
                    "kind": kind,
                    "group": group,
                    "title": title or name,
                    "name": name,
                    "summary": meta.get("description", ""),
                    "updated": _updated(meta, mtime),
                    "bytes": size,
                }
            )
            (notes if kind == "note" else logs)[page_id] = plain
            counts[kind] += 1
    pages.sort(key=lambda p: (p["source"], p["group"], p["path"]))
    for section, texts in (("notes", notes), ("logs", logs)):
        (data / f"search-{section}.json").write_bytes(_json({"version": 1, "texts": texts}))
    index = {"version": 1, "withheld": len(withheld), "pages": pages}
    manifest = {"data/index.json": hashlib.sha256(_json(index)).hexdigest()}
    for file in _files(stage, notes=False):
        manifest[file.relative_to(stage).as_posix()] = hashlib.sha256(file.read_bytes()).hexdigest()
    (data / "index.json").write_bytes(_json(dict(index, generated=now.astimezone(UTC).isoformat())))
    return BuildResult(len(pages), counts, sorted(withheld), hashlib.sha256(_json(manifest)).hexdigest())


def build(out: Path, sources: list[Source], *, assets: Path, now: datetime | None = None) -> BuildResult:
    out = _plain(out)
    assets = _plain(assets)
    if is_reparse_point(assets / "index.html") or not (assets / "index.html").is_file():
        raise ValueError("缺少網站資源 index.html")
    sources = [Source(s.label, _plain(s.root)) for s in sources]
    if any(s.root.is_relative_to(assets) or assets.is_relative_to(s.root) for s in sources):
        raise ValueError("網站資源與筆記來源不可重疊，以免原文直接被複製")
    for root in [assets, *(s.root for s in sources)]:
        if not root.is_dir():
            raise ValueError(f"找不到來源資料夾：{root}")
        if out.is_relative_to(root) or root.is_relative_to(out):
            raise ValueError("輸出與來源資料夾不可重疊")
    _check_out(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=out.parent))
    stage = work / "new"
    old = work / "old"
    installed = False
    try:
        # 裡面是私人筆記的副本,同一台機器的其他帳號不該讀得到
        stage.mkdir(mode=0o700)
        result = _render(stage, sources, assets, now or datetime.now(UTC))
        _check_out(out)
        if out.exists():
            os.replace(out, old)
        try:
            os.replace(stage, out)
        except OSError:
            if old.exists():
                os.replace(old, out)
            raise
        installed = True
        return result
    finally:
        # 若還原也失敗，保留原目錄供救援。
        if installed or not old.exists():
            shutil.rmtree(work, ignore_errors=True)
