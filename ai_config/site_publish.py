"""Deploy the private notes Worker through Cloudflare's direct upload API."""

import base64
import hashlib
import json
import os
import re
import secrets
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import site_config as state
from .locking import exclusive_lock
from .safety import is_reparse_point
from .site_config import SiteConfig, SiteError
from .site_worker import WORKER_JS

_API = "https://api.cloudflare.com/client/v4"
_LIMIT = 8 * 1024 * 1024
_SETTLE_TRIES = 12
_SETTLE_SECONDS = 5
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_APPS = "/access/apps"
_WORKERS = "/workers/workers"
# With nosniff, Windows registry overrides such as .js = text/plain break the reader.
_MIME = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".css": "text/css",
    ".md": "text/markdown",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _Unlocked(SiteError):
    """The lock is not what setup made: close the site instead of only stopping."""


def _exchange(request: Request, *, body: bool = True) -> tuple[int, str, bytes]:
    try:
        response = build_opener(_NoRedirect()).open(request, timeout=25)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read(_LIMIT + 1) if body else b""
        if len(raw) > _LIMIT:
            raise SiteError("網站回應超過大小限制")
        return response.code, response.headers.get("Location", ""), raw


def _send(request: Request, *, body: bool = True) -> tuple[int, str, bytes]:
    try:
        return _exchange(request, body=body)
    except (ValueError, OSError, HTTPException, OverflowError):
        pass
    raise SiteError("無法連線到網站服務")


def _require(condition: object) -> None:
    if not condition:
        raise SiteError("無法確認網站設定或 Cloudflare 回應,已停止")


def _locked(condition: object) -> None:
    if not condition:
        raise _Unlocked("Cloudflare 上的登入規則跟當初設定的不一樣")


def _id(value: str) -> str:
    _require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", value))
    return value


def _multipart(parts: list[tuple[str, str, bytes]]) -> tuple[str, bytes]:
    boundary = secrets.token_hex(24)
    data = bytearray()
    for field, mime, value in parts:
        filename = "" if field == "metadata" else f'; filename="{field}"'
        data.extend(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"{filename}\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode()
        )
        data.extend(value)
        data.extend(b"\r\n")
    data.extend(f"--{boundary}--\r\n".encode())
    return "multipart/form-data; boundary=" + boundary, bytes(data)


class _Client:
    def __init__(self, account: str):
        self.token = state.read_token()
        self.prefix = ""
        if not account:
            accounts = self.listing("/accounts")
            if len(accounts) != 1:
                raise SiteError("請用 --account 指定 Cloudflare 帳號 ID")
            account = accounts[0]["id"]
        self.account = _id(account)
        self.prefix = "/accounts/" + self.account

    def request(
        self,
        path: str,
        method: str = "GET",
        *,
        data: dict | None = None,
        parts: list[tuple[str, str, bytes]] | None = None,
        jwt: str | None = None,
        expected: int | None = None,
    ) -> dict:
        mime = "application/json"
        body = json.dumps(data).encode() if data is not None else None
        if parts is not None:
            mime, body = _multipart(parts)
        credential = self.token if jwt is None else jwt
        _require(isinstance(credential, str) and re.fullmatch(r"[A-Za-z0-9._~-]+", credential))
        request = Request(  # noqa: S310 - fixed HTTPS API origin, redirects disabled
            _API + self.prefix + path,
            method=method,
            data=body,
            headers={"Authorization": "Bearer " + credential, "Content-Type": mime},
        )
        for attempt in range(3):
            code, _, raw = _send(request)
            # Retrying an ambiguous create could duplicate an Access application.
            if code != 429 and (not 500 <= code < 600 or (path in (_APPS, _WORKERS) and method == "POST")):
                break
            if attempt < 2:
                time.sleep(1 << attempt)
        if b"access.api.error.not_enabled" in raw:
            raise SiteError("請先到 Cloudflare 控制台啟用 Zero Trust 免費版")
        if not 200 <= code < 300 or (expected is not None and expected != code):
            hint = ";token 不對,或少了權限" if code in (400, 401, 403) and jwt is None else ""
            raise SiteError(f"Cloudflare 請求失敗（{method} {path.partition('?')[0]} HTTP {code}{hint}）")
        if method == "DELETE" and code == 204:
            return {"result": {}}
        envelope = json.loads(raw)
        _require(envelope["success"] is True and "result" in envelope)
        return envelope

    def listing(self, path: str) -> list[dict]:
        rows = []
        for page in range(1, 101):
            result = self.request(f"{path}?page={page}")
            items = result["result"]
            _require(isinstance(items, list) and all(isinstance(item, dict) for item in items))
            rows.extend(items)
            info = result.get("result_info", {})
            _require(info.get("page", page) == page and not info.get("cursor"))
            if "total_pages" in info:
                if page < info["total_pages"]:
                    continue
            elif "total_count" in info and len(rows) < info["total_count"]:
                continue
            _require(info.get("total_count", len(rows)) == len(rows))
            return rows
        raise SiteError("Cloudflare 清單頁數超過限制")


@contextmanager
def _operation() -> Iterator[None]:
    try:
        with exclusive_lock("site-publish.lock") as acquired:
            if not acquired:
                raise SiteError("網站正在更新,請稍後再試")
            yield
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, RuntimeError, OSError, OverflowError):
        raise SiteError("無法確認網站資料或 Cloudflare 回應,已停止") from None


def _validate_url(config: SiteConfig) -> None:
    _require(re.fullmatch(_LABEL, config.script_name))
    _require(re.fullmatch(_LABEL + r"\.cloudflareaccess\.com", config.team_domain))
    _require(re.fullmatch(r"https://" + config.script_name + r"\." + _LABEL + r"\.workers\.dev", config.url))


def _anonymous(url: str) -> "tuple[int, str]":
    request = Request(url, headers={"Cache-Control": "no-cache"})  # noqa: S310 - validated HTTPS origin
    try:
        # 只看狀態碼:公開的大檔讀到一半超過上限,會被當成連不上而不是外流
        code, location, _ = _send(request, body=False)
    except SiteError:
        return 0, ""
    return code, location


def verify_private(config: SiteConfig) -> None:
    _validate_url(config)
    login = "https://" + config.team_domain + "/cdn-cgi/access/login/"
    waits = _SETTLE_TRIES
    for path in ("/", "/index.html", "/data/index.json", "/data/search-notes.json"):
        while True:
            code, location = _anonymous(config.url + path)
            if code in (301, 302, 303, 307, 308) and location.startswith(login):
                break
            # 這些都沒有內容外流,剛開通時會短暫出現,可以等。403 是 Worker 自己擋的,
            # 看不出外層的 Access 還在不在,所以不算通過;有內容或轉去別處就不等
            settling = code in (0, 401, 403, 404) or 500 <= code < 600
            if not settling:
                raise _Unlocked(f"沒登入的人打得開網站（{path} HTTP {code}）")
            if not waits:
                raise SiteError(f"網站沒有轉到登入頁（{path} {f'HTTP {code}' if code else '連不上'}）")
            waits -= 1
            time.sleep(_SETTLE_SECONDS)


def _script(c: SiteConfig) -> str:
    return "/workers/scripts/" + _id(c.script_name)


def _worker(api: _Client, c: SiteConfig, tag: str, *, create: bool = False) -> None:
    matches = [w for w in api.listing(_WORKERS) if w["name"] == c.script_name]
    if not matches and create and not c.worker_id:
        worker = api.request(_WORKERS, "POST", data={
            "name": c.script_name, "tags": [tag], "subdomain": {"enabled": False, "previews_enabled": False},
        })["result"]
    elif len(matches) == 1:
        worker = matches[0]
    else:
        raise SiteError("無法確認原本的 Worker,已停止")
    if (
        worker["name"] != c.script_name
        or not isinstance(worker.get("tags"), list)
        or tag not in worker["tags"]
        or (c.worker_id and c.worker_id != worker["id"])
    ):
        raise SiteError("同名 Worker 不屬於這個網站,不會覆蓋")
    c.worker_id = _id(worker["id"])


def _route(api: _Client, c: SiteConfig, enabled: bool) -> None:
    desired = {"enabled": enabled, "previews_enabled": False}
    api.request(_script(c) + "/subdomain", "POST", data=desired)
    actual = api.request(_script(c) + "/subdomain")["result"]
    _require(all(actual[k] is v for k, v in desired.items()))


def _dest(c: SiteConfig) -> dict:
    return {"type": "worker", "worker_id": c.worker_id}


def _app(api: _Client, c: SiteConfig, *, create: bool = False) -> None:
    name = "acg-" + c.worker_id
    matches = [
        app
        for app in api.listing(_APPS)
        if app["name"] == name or any(d.get("worker_id") == c.worker_id for d in app.get("destinations") or [])
    ]
    if not matches and create and not c.app_id:
        policy = {"name": "Owner", "decision": "allow", "include": [{"email": {"email": c.owner_email}}]}
        app = api.request(
            _APPS, "POST", data={"name": name, "type": "self_hosted", "destinations": [_dest(c)], "policies": [policy]}
        )["result"]
    else:
        _locked(len(matches) == 1)
        app = matches[0]
    app_id = _id(app["id"])
    _locked(not c.app_id or c.app_id == app_id)
    detail = api.request(_APPS + "/" + app_id)["result"]
    _locked(detail["id"] == app_id and detail["name"] == name and detail["type"] == "self_hosted")
    destinations = detail.get("destinations") or []
    _locked(len(destinations) == 1 and all(destinations[0].get(k) == v for k, v in _dest(c).items()))
    # overrides 可以把某些路徑設成公開,cors_headers 可以讓別的網站讀已登入的內容
    _locked(not destinations[0].get("overrides"))
    _locked(not detail.get("options_preflight_bypass") and not detail.get("cors_headers"))
    aud = _id(detail["aud"])
    _locked(not c.aud or c.aud == aud)
    policies = detail.get("policies") or []
    _locked(len(policies) == 1)
    policy = policies[0]
    if "decision" not in policy:
        policy = api.request("/access/policies/" + _id(policy["id"]))["result"]
    _locked(policy["decision"] == "allow" and policy["include"] == [{"email": {"email": c.owner_email}}])
    c.app_id, c.aud = app_id, aud


def _origin(api: _Client, c: SiteConfig) -> None:
    domain = api.request("/access/organizations")["result"]["auth_domain"]
    subdomain = api.request("/workers/subdomain")["result"]["subdomain"]
    url = f"https://{c.script_name}.{subdomain}.workers.dev"
    _require(not c.team_domain or c.team_domain == domain)
    _require(not c.url or c.url == url)
    c.team_domain, c.url = domain, url
    _validate_url(c)


def _deploy(api: _Client, c: SiteConfig, tag: str, jwt: str | None = None) -> None:
    bindings = [
        {"type": "plain_text", "name": name, "text": text}
        for name, text in (("TEAM_DOMAIN", c.team_domain), ("POLICY_AUD", c.aud), ("OWNER_EMAIL", c.owner_email))
        if text
    ]
    metadata: dict = {
        "main_module": "worker.js",
        "compatibility_date": "2025-04-01",
        "tags": [tag],
        "bindings": bindings,
    }
    if jwt is not None:
        _require(isinstance(jwt, str) and jwt)
        metadata["assets"] = {"jwt": jwt, "config": {"run_worker_first": True}}
        bindings.append({"type": "assets", "name": "ASSETS"})
    _worker(api, c, tag)
    api.request(
        _script(c),
        "PUT",
        parts=[
            ("metadata", "application/json", json.dumps(metadata).encode()),
            ("worker.js", "application/javascript+module", WORKER_JS.encode()),
        ],
    )


def _close(api: _Client, c: SiteConfig) -> None:
    try:
        _route(api, c, False)
    except (SiteError, KeyError, IndexError, TypeError, ValueError, AttributeError, RuntimeError, OSError):
        raise SiteError("驗證失敗且無法確認關站,請立即到 Cloudflare 控制台停用 workers.dev") from None


@contextmanager
def _close_on_failure(api: _Client, c: SiteConfig) -> Iterator[None]:
    passed = False
    try:
        yield
        passed = True
    finally:
        if not passed:
            _close(api, c)


@contextmanager
def _close_if_unlocked(api: _Client, c: SiteConfig) -> Iterator[None]:
    """For a site already online: a dropped connection must not take it down, an open lock must."""
    try:
        yield
    except _Unlocked as exc:
        _close(api, c)
        raise SiteError(f"{exc};已先關閉網站") from None


def setup(owner_email: str, *, account_id: str = "", script_name: str = "acg-notes") -> SiteConfig:
    owner_email = owner_email.lower()
    with _operation():
        c = state.load()
        _require(re.fullmatch(_LABEL, script_name))
        _require(owner_email.isascii() and re.fullmatch(r"[^@\s]+@[^@\s]+", owner_email))
        api = _Client(account_id or c.account_id)
        if c.ready:
            _require((api.account, script_name, owner_email) == (c.account_id, c.script_name, c.owner_email))
            tag = state.ownership_tag()
            _origin(api, c)
            _worker(api, c, tag)
            with _close_if_unlocked(api, c):
                _app(api, c)
                route = api.request(_script(c) + "/subdomain")["result"]
                if route["enabled"] is True:
                    _locked(route["previews_enabled"] is False)
                    verify_private(c)
                    return c
            # A failed deployment may have left unverified assets behind.
            # Replace them with an empty guarded Worker before reopening.
            _require(route["enabled"] is False)
            _deploy(api, c, tag)
            with _close_on_failure(api, c):
                _route(api, c, True)
                verify_private(c)
            c.last_digest = c.last_publish = ""
            state.save(c)
            return c
        c = SiteConfig(account_id=api.account, script_name=script_name, owner_email=owner_email, sources=c.sources)
        _origin(api, c)
        tag = state.ownership_tag(create=True)
        _worker(api, c, tag, create=True)
        _deploy(api, c, tag)
        _app(api, c, create=True)
        _deploy(api, c, tag)
        with _close_on_failure(api, c):
            _route(api, c, True)
            verify_private(c)
        state.save(c)
        return c


def _preflight(api: _Client, c: SiteConfig, tag: str) -> None:
    _origin(api, c)
    # 確認 Worker 是自己的之後才可能去關它
    _worker(api, c, tag)
    with _close_if_unlocked(api, c):
        _app(api, c)
        route = api.request(_script(c) + "/subdomain")["result"]
        if route["enabled"] is not True:
            raise SiteError("網站目前是關閉的;重新執行 site setup 會先放回空的網站再打開")
        _locked(route.get("previews_enabled") is False)
        verify_private(c)


def _assets(bundle: Path) -> tuple[dict, dict]:
    _require(bundle.is_dir() and not is_reparse_point(bundle))
    manifest = {}
    files = {}
    for path in sorted(bundle.rglob("*")):
        _require(not is_reparse_point(path))
        if path.is_dir():
            continue
        name = path.relative_to(bundle).as_posix()
        _require(
            re.fullmatch(
                r"index\.html|assets/[a-zA-Z0-9_./-]+|data/(?:index|search-notes|search-logs)\.json"
                r"|data/pages/[a-f0-9]{16}\.md",
                name,
            )
        )
        before = path.lstat()
        _require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            _require(os.path.samestat(before, os.fstat(stream.fileno())))
            raw = stream.read()
        value = base64.b64encode(raw)
        key = hashlib.sha256(value + path.suffix[1:].encode()).hexdigest()[:32]
        manifest["/" + name] = {"hash": key, "size": len(raw)}
        mime = _MIME.get(path.suffix.lower(), "application/octet-stream")
        files[key] = (key, mime, value)
    _require("/index.html" in manifest and "/data/index.json" in manifest)
    return manifest, files


def _upload(api: _Client, c: SiteConfig, bundle: Path) -> str:
    manifest, files = _assets(bundle)
    session = api.request(_script(c) + "/assets-upload-session", "POST", data={"manifest": manifest})["result"]
    jwt = session["jwt"]
    buckets = session["buckets"]
    _require(isinstance(buckets, list))
    remaining = set(files)
    for bucket in buckets:
        _require(isinstance(bucket, list) and bucket)
        for key in bucket:
            _require(key in remaining)
            remaining.remove(key)
    for i, bucket in enumerate(buckets):
        final = i == len(buckets) - 1
        result = api.request(
            "/workers/assets/upload?base64=true",
            "POST",
            parts=[files.pop(key) for key in bucket],
            jwt=jwt,
            expected=201 if final else 202,
        )["result"]
        if final:
            jwt = result["jwt"]
    _require(isinstance(jwt, str) and jwt)
    return jwt


def _configured() -> SiteConfig:
    c = state.load()
    if not c.ready:
        raise SiteError("請先設定網站")
    _validate_url(c)
    return c


def publish(bundle: Path, digest: str) -> str:
    with _operation():
        c = _configured()
        api = _Client(c.account_id)
        tag = state.ownership_tag()
        _preflight(api, c, tag)
        jwt = _upload(api, c, bundle)
        with _close_on_failure(api, c):
            _deploy(api, c, tag, jwt)
            _preflight(api, c, tag)
        c.last_digest = digest
        c.last_publish = datetime.now(UTC).isoformat()
        state.save(c)
        return c.url


def check() -> None:
    """What a night without changes runs: the same look at the lock, nothing uploaded."""
    with _operation():
        c = _configured()
        _preflight(_Client(c.account_id), c, state.ownership_tag())


def take_down() -> None:
    """Delete what setup made. A run cut short can be repeated: what is already gone is skipped."""
    with _operation():
        c = _configured()
        api = _Client(c.account_id)
        if any(w["name"] == c.script_name for w in api.listing(_WORKERS)):
            _worker(api, c, state.ownership_tag())
            _route(api, c, False)
            api.request(_script(c), "DELETE")
        for app in api.listing(_APPS):
            # 規則被人改過也要刪,只認當初建的那個編號與名稱
            if app["id"] == c.app_id and app["name"] == "acg-" + c.worker_id:
                api.request(_APPS + "/" + _id(c.app_id), "DELETE")
        state.save(SiteConfig(sources=c.sources))
        state.forget_token()
