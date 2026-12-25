import base64
import hashlib
import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit
from urllib.request import Request

import pytest

from ai_config import autoupdate, locking
from ai_config import site_config as cfg
from ai_config import site_publish as site
from ai_config.site_config import SiteError

OWNER = "owner@example.org"
TEAM = "team.cloudflareaccess.com"
TOKEN = "test-private-value"
ACCOUNT = "a" * 32
URL = "https://acg-notes.demo.workers.dev"
LOGIN = "https://" + TEAM + "/cdn-cgi/access/login/example.org"


class Cloud:
    def __init__(self):
        self.workers = []
        self.apps = []
        self.events = []
        self.route = {}
        self.status = 302
        self.location = LOGIN
        self.fail_after = False
        self.empty = False
        self.disabled = False
        self.buckets = []

    def __call__(self, request, *, body=True):
        if urlsplit(request.full_url).hostname != "api.cloudflare.com":
            assert body is False
        url = urlsplit(request.full_url)
        method = request.get_method()
        auth = request.get_header("Authorization")
        if url.hostname != "api.cloudflare.com":
            assert url.hostname == urlsplit(URL).hostname
            assert auth is None and method == "GET"
            self.events.append(url.path)
            return self.status, self.location, b""

        path = url.path.removeprefix("/client/v4/accounts/" + ACCOUNT)
        body = request.data or b""
        upload = path == "/workers/assets/upload"
        assert auth == "Bearer " + ("session" if upload else TOKEN)
        status = 200
        if path == "/client/v4/accounts":
            result = [{"id": ACCOUNT}]
        elif path == "/access/organizations":
            if self.disabled:
                return 400, "", b'{"success":false,"errors":[{"message":"access.api.error.not_enabled"}]}'
            result = {"auth_domain": TEAM}
        elif path == "/workers/subdomain":
            result = {"subdomain": "demo"}
        elif path == "/workers/workers":
            if method == "POST":
                assert not self.workers
                result = dict(json.loads(body), id="worker")
                self.workers.append(result)
            else:
                result = self.workers
        elif path == "/access/apps":
            if method == "POST":
                assert not self.apps
                self.events.append("create")
                result = dict(json.loads(body), id="app", aud="aud")
                self.apps.append(result)
            else:
                result = self.apps
        elif path == "/access/apps/app":
            result = self.apps[0]
            if method == "DELETE":
                self.events.append("delete-app")
                self.apps.clear()
        elif path.endswith("/subdomain"):
            if method == "POST":
                self.route = json.loads(body)
                assert self.route["previews_enabled"] is False
                self.events.append("on" if self.route["enabled"] else "off")
            result = self.route
        elif path.endswith("/assets-upload-session"):
            self.events.append("manifest")
            manifest = json.loads(body)["manifest"]
            digest = hashlib.sha256(base64.b64encode(b"demo") + b"html").hexdigest()[:32]
            assert manifest["/index.html"] == {"hash": digest, "size": 4}
            self.buckets = [] if self.empty else [[v["hash"]] for v in manifest.values()]
            result = {"jwt": "session", "buckets": self.buckets}
        elif upload:
            assert url.query == "base64=true"
            key = self.buckets.pop(0)[0]
            assert f'name="{key}"; filename="{key}"'.encode() in body
            self.events.append("upload")
            status = 202 if self.buckets else 201
            result = {} if self.buckets else {"jwt": "done"}
        elif path == "/workers/scripts/acg-notes":
            result = {}
            if method == "DELETE":
                self.events.append("delete-worker")
                self.workers.clear()
            else:
                assert method == "PUT" and b"application/javascript+module" in body
                metadata = json.loads(body.split(b"\r\n\r\n")[1].split(b"\r\n")[0])
                bindings = {b["name"]: b.get("text") for b in metadata.get("bindings", [])}
                if "assets" in metadata:
                    self.events.append("deploy")
                    assert metadata["assets"]["jwt"] == ("session" if self.empty else "done")
                    assert metadata["assets"]["config"]["run_worker_first"] is True
                    assert "ASSETS" in bindings and bindings["POLICY_AUD"] == "aud"
                    if self.fail_after:
                        self.status = 200
                else:
                    self.events.append("guard" if bindings.get("POLICY_AUD") else "deny")
        else:
            pytest.fail(path)
        return status, "", json.dumps({"success": True, "result": result}).encode()


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    monkeypatch.setattr(autoupdate, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(locking, "BACKUP_BASE", tmp_path / "locks")
    remote = Cloud()
    monkeypatch.setattr(site, "_exchange", remote)
    monkeypatch.setattr(site.time, "sleep", lambda seconds: None)
    cfg.save_token(TOKEN)
    return remote


@pytest.fixture
def bundle(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "index.html").write_bytes(b"demo")
    (out / "data").mkdir()
    (out / "data/index.json").write_bytes(b"{}")
    return out


PROBES = ["/", "/index.html", "/data/index.json", "/data/search-notes.json"]


@pytest.mark.parametrize("empty", [True, False])
def test_lifecycle(cloud, bundle, empty):
    assert not cfg.load().ready
    sources = [{"label": "kb", "path": "library"}]
    cfg.save(cfg.SiteConfig(sources=sources))
    assert site.setup(OWNER).ready
    assert cloud.events == ["deny", "create", "guard", "on", *PROBES]
    assert site.setup(OWNER).sources == sources
    cloud.events.clear()
    cloud.empty = empty
    assert site.publish(bundle, "first") == URL
    assert cloud.events == [*PROBES, "manifest", *([] if empty else ["upload", "upload"]), "deploy", *PROBES]
    assert cfg.load().last_digest == "first" and cfg.load().last_publish
    assert TOKEN not in cfg.config_path().read_text(encoding="utf-8")
    site.take_down()
    assert cloud.events[-3:] == ["off", "delete-worker", "delete-app"]
    assert not cfg.load().ready


def test_existing_worker(cloud):
    cloud.workers.append({"name": "acg-notes", "id": "other"})
    with pytest.raises(SiteError):
        site.setup(OWNER)
    assert not cloud.events


def test_resume(cloud):
    cloud.status = 404
    with pytest.raises(SiteError):
        site.setup(OWNER)
    assert not cfg.load().ready
    cloud.status = 302
    assert site.setup(OWNER).ready
    assert cloud.events.count("create") == 1


@pytest.mark.parametrize(
    "fault", ["worker", "app", "target", "aud", "owner", "extra", "preview", "missing", "bypass", "off"]
)
def test_refuse_upload(cloud, bundle, fault):
    site.setup(OWNER)
    app = cloud.apps[0]
    policy = app["policies"][0]
    if fault == "worker":
        cloud.workers[0]["id"] = "different"
    elif fault == "app":
        cloud.apps.clear()
    elif fault == "target":
        app["destinations"][0]["worker_id"] = "different"
    elif fault == "aud":
        app["aud"] = "other"
    elif fault == "owner":
        policy["include"][0]["email"]["email"] = "other@example.org"
    elif fault == "extra":
        app["policies"].append(policy)
    elif fault == "preview":
        cloud.route["previews_enabled"] = True
    elif fault == "missing":
        del cloud.route["previews_enabled"]
    elif fault == "bypass":
        policy["decision"] = "bypass"
    else:
        cloud.route["enabled"] = False
    with pytest.raises(SiteError):
        site.publish(bundle, "bad")
    assert "manifest" not in cloud.events


@pytest.mark.parametrize(
    "status,location",
    [
        (200, ""),
        (403, ""),
        (404, ""),
        (500, ""),
        (301, "https://evil.example/"),
        (302, "https://" + TEAM + "@evil.example/cdn-cgi/access/login/"),
        (302, "https://" + TEAM + "/other"),
    ],
)
def test_bad_probe(cloud, bundle, status, location):
    site.setup(OWNER)
    cloud.status, cloud.location = status, location
    with pytest.raises(SiteError):
        site.publish(bundle, "bad")
    assert "manifest" not in cloud.events


def test_shutdown(cloud, bundle):
    site.setup(OWNER)
    cloud.fail_after = True
    with pytest.raises(SiteError):
        site.publish(bundle, "bad")
    assert cloud.events[-4:] == ["deploy", "/", "off", "off"]
    assert not cfg.load().last_publish


def test_disabled(cloud):
    cloud.disabled = True
    with pytest.raises(SiteError, match="Zero Trust"):
        site.setup(OWNER)
    assert "create" not in cloud.events


def test_token(cloud, tmp_path):
    path = cfg.config_path().with_name("site-token")
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    cfg.forget_token()
    assert not path.exists()
    target = tmp_path / "outside"
    target.write_bytes(b"fake")
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("無法建立符號連結")
    with pytest.raises(SiteError):
        cfg.save_token(TOKEN)
    with pytest.raises(SiteError):
        cfg.read_token()
    assert target.read_bytes() == b"fake"


def test_error_redacted(cloud, monkeypatch, capsys):
    def fail(request, *, body=True):
        raise OSError(request.get_header("Authorization"))

    monkeypatch.setattr(site, "_exchange", fail)
    with pytest.raises(SiteError) as error:
        site.setup(OWNER)
    assert TOKEN not in str(error.value) + str(capsys.readouterr())


def test_recover_disabled_site(cloud, bundle):
    site.setup(OWNER)
    cloud.fail_after = True
    with pytest.raises(SiteError):
        site.publish(bundle, "bad")
    cloud.status = 302
    assert site.setup(OWNER).ready
    assert cloud.route == {"enabled": True, "previews_enabled": False}


def test_invalid_upload_plan(cloud, bundle, monkeypatch):
    site.setup(OWNER)

    def broken(request, *, body=True):
        status, location, body = cloud(request, body=body)
        if request.full_url.endswith("assets-upload-session"):
            data = json.loads(body)
            data["result"]["buckets"].append(["unrequested"])
            body = json.dumps(data).encode()
        return status, location, body

    monkeypatch.setattr(site, "_exchange", broken)
    with pytest.raises(SiteError):
        site.publish(bundle, "bad")
    assert "upload" not in cloud.events


@pytest.mark.parametrize("code", [429, 503, 302])
def test_bounded_retries(cloud, monkeypatch, code):
    calls = []

    def fail(request, *, body=True):
        calls.append(request.full_url)
        return code, "https://example.org/", TOKEN.encode()

    monkeypatch.setattr(site, "_exchange", fail)
    with pytest.raises(SiteError) as error:
        site.setup(OWNER)
    assert TOKEN not in str(error.value)
    assert len(calls) == (1 if code == 302 else 3)


def test_missing_or_invalid_state(cloud, bundle):
    with pytest.raises(SiteError):
        site.publish(bundle, "bad")
    with pytest.raises(SiteError):
        site.take_down()
    cfg.config_path().write_bytes(b'{"sources":[{}]}')
    with pytest.raises(SiteError):
        cfg.load()
    assert not cloud.events


@pytest.mark.skipif(os.name != "posix", reason="POSIX 權限")
def test_token_private_before_write(cloud, monkeypatch):
    original = os.fdopen
    modes = []

    def inspect(fd, *args, **kwargs):
        modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return original(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", inspect)
    cfg.save_token(TOKEN)
    assert modes == [0o600]


def test_http_redirect_and_size_limit(monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/other")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"too long")

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(site, "_LIMIT", 4)
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            request = Request(base + "/redirect", headers={"Authorization": "Bearer " + TOKEN})  # noqa: S310 - loopback
            assert site._exchange(request)[:2] == (302, "/other")
            assert requests == ["/redirect"]
            with pytest.raises(SiteError):
                site._exchange(Request(base + "/big"))  # noqa: S310 - loopback
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_asset_types_ignore_host_registry(bundle, monkeypatch):
    assets = bundle / "assets"
    assets.mkdir()
    (assets / "reader.js").write_bytes(b"1")
    monkeypatch.setattr("mimetypes.guess_type", lambda name: ("text/plain", None))
    manifest, files = site._assets(bundle)
    assert files[manifest["/assets/reader.js"]["hash"]][1] == "text/javascript"


def test_unexpected_file_stops_upload(cloud, bundle):
    site.setup(OWNER)
    (bundle / "stray.txt").write_bytes(b"private")
    with pytest.raises(SiteError):
        site.publish(bundle, "bad")
    assert "manifest" not in cloud.events


@pytest.mark.parametrize("fault", ["public", "owner", "extra", "preview", "bypass", "override", "cors", "app"])
@pytest.mark.parametrize("command", ["check", "publish", "setup"])
def test_an_open_lock_closes_a_site_that_is_online(cloud, bundle, fault, command):
    site.setup(OWNER)
    app = cloud.apps[0]
    if fault == "public":
        cloud.status = 200
    elif fault == "owner":
        app["policies"][0]["include"][0]["email"]["email"] = "other@example.org"
    elif fault == "extra":
        app["policies"].append(app["policies"][0])
    elif fault == "preview":
        cloud.route["previews_enabled"] = True
    elif fault == "bypass":
        app["policies"][0]["decision"] = "bypass"
    elif fault == "override":
        app["destinations"][0]["overrides"] = [{"path_pattern": "/data/*", "behavior": "public"}]
    elif fault == "cors":
        app["cors_headers"] = {"allow_all_origins": True}
    else:
        cloud.apps.clear()
    run = {"check": site.check, "publish": lambda: site.publish(bundle, "x"), "setup": lambda: site.setup(OWNER)}
    with pytest.raises(SiteError):
        run[command]()
    assert cloud.events[-1] == "off" and "manifest" not in cloud.events


def test_a_dropped_connection_does_not_close_the_site(cloud):
    site.setup(OWNER)
    cloud.status = 503
    with pytest.raises(SiteError):
        site.check()
    assert "off" not in cloud.events


def test_another_owners_worker_is_never_closed(cloud, bundle):
    site.setup(OWNER)
    cloud.workers[0]["tags"] = ["someone-else"]
    cloud.status = 200
    with pytest.raises(SiteError):
        site.check()
    assert "off" not in cloud.events


@pytest.mark.parametrize("gone", ["workers", "apps", "both"])
def test_taking_down_can_be_repeated(cloud, gone):
    site.setup(OWNER)
    cloud.apps.append({"id": "old", "name": "bookmark", "destinations": None})
    for name in ("workers", "apps") if gone == "both" else (gone,):
        setattr(cloud, name, [x for x in getattr(cloud, name) if x["id"] == "old"])
    site.take_down()
    assert not cfg.load().ready
    assert not cloud.workers and [app["id"] for app in cloud.apps] == (["old"] if gone != "workers" else [])
