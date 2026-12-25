"""Serve a built notes site on this machine only, for a look before it goes online.

Other accounts on the same machine can reach 127.0.0.1 too, so the pages sit
under a path that cannot be guessed, and the Host header has to name this
machine, which stops DNS rebinding.
"""

import functools
import hmac
import http.server
import secrets
from pathlib import Path
from typing import ClassVar
from urllib.parse import unquote, urlsplit

_LOCAL_NAMES = {"127.0.0.1", "localhost"}
# 跟 site_worker 送的一樣:預覽沒事、上線才被 CSP 擋掉的錯要在這裡就看到
SECURITY_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
}


class _Handler(http.server.SimpleHTTPRequestHandler):
    # Windows 的登錄檔會把 .js 說成 text/plain,配上 nosniff 整頁就不會動
    extensions_map: ClassVar[dict[str, str]] = {
        ".html": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".md": "text/markdown; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".webmanifest": "application/manifest+json; charset=utf-8",
        "": "application/octet-stream",
    }

    def __init__(self, *args, secret: str, **kwargs) -> None:
        self._secret = secret
        super().__init__(*args, **kwargs)

    def _allowed(self) -> bool:
        host = self.headers.get("Host", "").rsplit(":", 1)[0]
        path = urlsplit(self.path).path
        prefix, _, rest = path.lstrip("/").partition("/")
        if host not in _LOCAL_NAMES or not hmac.compare_digest(prefix.encode(), self._secret.encode()):
            return False
        # 反斜線在 Windows 也是路徑分隔
        if not path.startswith(f"/{self._secret}/") or "\\" in unquote(rest):
            return False
        self.path = "/" + rest
        return True

    def send_head(self):
        if not self._allowed():
            self.send_error(404)
            return None
        return super().send_head()

    def list_directory(self, path):
        self.send_error(404)

    def end_headers(self) -> None:
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()

    def log_message(self, format: str, *args) -> None:
        # 網址帶著那段猜不到的路徑,不印到終端機紀錄裡
        return


def server(root: Path, port: int = 0) -> "tuple[http.server.ThreadingHTTPServer, str]":
    secret = secrets.token_urlsafe(24)
    handler = functools.partial(_Handler, directory=str(root), secret=secret)
    made = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    return made, f"http://127.0.0.1:{made.server_address[1]}/{secret}/"
