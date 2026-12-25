"""`acg site`: what the command does around building and publishing."""

import http.client
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from ai_config import nightly, site_build, site_config, site_preview, site_publish
from ai_config.commands import site


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    memory = tmp_path / "data" / "memory"
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text("# 索引\n", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text("<!doctype html><title>x</title>", encoding="utf-8")
    seen: dict = {"memory": memory, "published": [], "verified": 0, "nightly": set()}
    monkeypatch.setattr("ai_config.memory_paths.memory_dir", lambda: memory)
    monkeypatch.setattr(site, "assets_dir", lambda: assets)
    monkeypatch.setattr(site_config, "config_path", lambda: tmp_path / "state" / "site.json")
    monkeypatch.setattr(nightly, "enabled", lambda feature: feature in seen["nightly"])
    monkeypatch.setattr(nightly, "turn_on", lambda feature: seen["nightly"].add(feature) or [])
    monkeypatch.setattr(nightly, "turn_off", lambda feature: seen["nightly"].discard(feature) or [])

    def check() -> None:
        seen["verified"] += 1

    def publish(bundle: Path, digest: str) -> str:
        seen["published"].append(digest)
        config = site_config.load()
        config.last_digest = digest
        site_config.save(config)
        return config.url

    monkeypatch.setattr(site_publish, "check", check)
    monkeypatch.setattr(site_publish, "publish", publish)
    return seen


def _online() -> None:
    config = site_config.load()
    for field in ("account_id", "script_name", "owner_email", "team_domain", "aud", "app_id", "worker_id"):
        setattr(config, field, "x")
    config.url = "https://notes.example.invalid"
    site_config.save(config)


def test_nothing_is_uploaded_before_setup(world: dict) -> None:
    assert site.run_site(["publish"]) == 1
    assert world["published"] == []


def test_an_unchanged_night_uploads_nothing_but_still_checks_the_lock(world: dict) -> None:
    _online()
    assert site.run_site(["publish"]) == 0
    assert world["nightly"] == {"site"}
    assert site.run_site(["publish", "--if-changed"]) == 0
    assert (len(world["published"]), world["verified"]) == (1, 1)
    (world["memory"] / "new.md").write_text("# 新的\n", encoding="utf-8")
    assert site.run_site(["publish", "--if-changed"]) == 0
    assert len(world["published"]) == 2


def test_a_missing_folder_stops_the_upload(world: dict, tmp_path: Path) -> None:
    _online()
    folder = tmp_path / "kb"
    folder.mkdir()
    assert site.run_site(["add", str(folder)]) == 0
    assert site.run_site(["add", str(folder)]) == 1
    folder.rmdir()
    assert site.run_site(["publish"]) == 1
    assert world["published"] == []
    assert site.run_site(["remove", "kb"]) == 0
    assert site.run_site(["publish"]) == 0


@pytest.mark.parametrize(
    "args", [["nope"], ["setup"], ["setup", "no-at"], ["publish", "--force"], ["preview", "--port", "x"]],
)
def test_wrong_arguments_only_print_the_usage(world: dict, args: list, capsys: pytest.CaptureFixture) -> None:
    assert site.run_site(args) == 1
    assert "Usage:" in "".join(capsys.readouterr())
    assert world["published"] == []


def test_the_nightly_run_updates_the_site_last(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list = []
    monkeypatch.setattr(nightly, "enabled", lambda feature: feature in {"repos", "site"})
    monkeypatch.setattr(nightly, "ensure_user_paths", lambda: None)
    monkeypatch.setattr(nightly, "_run_installed", lambda args, timeout, label: ran.append(args) or 0)
    assert nightly.run(12) == 0
    assert ran == [["repos", "sync"], ["site", "publish", "--if-changed"]]


@pytest.fixture
def preview(tmp_path: Path):
    root = tmp_path / "site"
    (root / "data").mkdir(parents=True)
    (root / "index.html").write_text("home", encoding="utf-8")
    (root / "app.js").write_text("1", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")
    made, url = site_preview.server(root)
    thread = threading.Thread(target=made.serve_forever, daemon=True)
    thread.start()
    yield url
    made.shutdown()
    made.server_close()


def _get(url: str, host: str = "") -> "tuple[int, dict, bytes]":
    # http.client 原樣送出路徑,../ 不會先被整理掉
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=5)
    try:
        connection.request("GET", parts.path, headers={"Host": host or parts.netloc})
        reply = connection.getresponse()
        return reply.status, {k.lower(): v for k, v in reply.getheaders()}, reply.read()
    finally:
        connection.close()


def test_the_preview_opens_only_under_its_own_address(preview: str) -> None:
    status, headers, body = _get(preview)
    assert (status, body) == (200, b"home")
    assert headers["content-security-policy"] == site_preview.SECURITY_HEADERS["Content-Security-Policy"]
    assert _get(preview + "app.js")[1]["content-type"].startswith("text/javascript")
    origin = preview.rsplit("/", 2)[0]
    for url in (
        origin + "/", origin + "/index.html", preview[:-2] + "/", preview + "data/",
        preview + "../../outside.txt", preview + "%2e%2e/outside.txt", preview + "..%5coutside.txt",
    ):
        status, _headers, body = _get(url)
        assert status in {301, 404}, url
        assert b"secret" not in body and body != b"home", url
    assert _get(preview, host="evil.example")[0] == 404


def test_the_preview_sends_the_headers_the_worker_sends() -> None:
    from ai_config.site_worker import WORKER_JS

    flat = re.sub(r"\s+", " ", WORKER_JS)
    for name, value in site_preview.SECURITY_HEADERS.items():
        assert name.lower() in flat.lower()
        for part in value.split("; "):
            assert part in flat, (name, part)


def test_every_source_label_is_built(world: dict, tmp_path: Path) -> None:
    folder = tmp_path / "books"
    folder.mkdir()
    (folder / "a.md").write_text("# A\n", encoding="utf-8")
    assert site.run_site(["add", str(folder), "書"]) == 0
    assert [source.label for source in site._sources(site_config.load())] == ["memory", "書"]
    assert isinstance(site._build(tmp_path / "out")[1], site_build.BuildResult)


@pytest.mark.parametrize("pasted", ["cfut_abc-123", "\x1b[200~cfut_abc-123\x1b[201~", "  cfut_abc-123\r"])
def test_a_pasted_token_is_saved_without_the_terminals_paste_marks(
    world: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, pasted: str
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr(site.getpass, "getpass", lambda prompt: pasted)
    monkeypatch.setattr(site_publish, "setup", lambda email, account_id: site_config.SiteConfig(url="https://x"))
    assert site.run_site(["setup", "owner@example.org"]) == 0
    assert site_config.read_token() == "cfut_abc-123"
    assert "cfut_abc" not in "".join(capsys.readouterr())


@pytest.mark.parametrize("pasted, reason", [("", "還沒有"), ("\x16", "不像"), ("two words", "不像")])
def test_a_token_that_did_not_arrive_is_told_apart_from_a_bad_one(
    world: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, pasted: str, reason: str
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr(site.getpass, "getpass", lambda prompt: pasted)
    monkeypatch.setattr(site_publish, "setup", lambda email, account_id: site_config.read_token())
    assert site.run_site(["setup", "owner@example.org"]) == 1
    assert reason in "".join(capsys.readouterr())
