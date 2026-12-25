"""Local state for the private site, separate from synchronized data."""

import json
import os
import re
import secrets
import stat
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .safety import is_reparse_point


class SiteError(Exception):
    """Safe to display without including request or credential details."""


@dataclass
class SiteConfig:
    account_id: str = ""
    script_name: str = ""
    owner_email: str = ""
    team_domain: str = ""
    aud: str = ""
    app_id: str = ""
    worker_id: str = ""
    url: str = ""
    last_digest: str = ""
    last_publish: str = ""
    sources: list[dict[str, str]] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return all(
            (
                self.account_id,
                self.script_name,
                self.owner_email,
                self.team_domain,
                self.aud,
                self.app_id,
                self.worker_id,
                self.url,
            )
        )


def config_path() -> Path:
    from .autoupdate import state_dir

    return state_dir() / "site.json"


def _check(path: Path) -> None:
    if any(is_reparse_point(p) for p in (path, *path.parents)):
        raise SiteError("網站設定路徑含有連結,已停止")


def _read(path: Path) -> str | None:
    _check(path)
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise SiteError("網站設定檔不是獨立的一般檔案")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not os.path.samestat(before, info):
                raise SiteError("讀取時網站設定檔已變動")
            if path.name == "site-token" and os.name == "posix" and info.st_mode & 0o077:
                raise SiteError("網站憑證權限過寬,請重新設定")
            return stream.read().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        raise SiteError("無法讀取網站設定") from None


def _write(path: Path, data: str) -> None:
    _check(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # mkstemp opens exclusively with mode 0600, even under a permissive umask.
        fd, name = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data.encode("utf-8"))
                stream.flush()
                os.fsync(fd)
            _check(path)
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
    except (OSError, UnicodeError):
        raise SiteError("無法儲存網站設定") from None


def load() -> SiteConfig:
    raw = _read(config_path())
    if raw is None:
        return SiteConfig()
    try:
        result = SiteConfig(**json.loads(raw))
        if not all(isinstance(v, str) for k, v in vars(result).items() if k != "sources"):
            raise ValueError
        if not isinstance(result.sources, list) or not all(
            isinstance(s, dict) and set(s) == {"label", "path"} and all(isinstance(v, str) and v for v in s.values())
            for s in result.sources
        ):
            raise ValueError
        return result
    except (ValueError, TypeError, RecursionError):
        raise SiteError("網站設定檔格式錯誤") from None


def save(config: SiteConfig) -> None:
    _write(config_path(), json.dumps(asdict(config), ensure_ascii=False))


def _token(value: str | None) -> str:
    if not value:
        raise SiteError("這台還沒有 Cloudflare API token;重跑 site setup 並貼上")
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", value):
        raise SiteError("貼上的內容不像 Cloudflare API token(夾了空白或其他字元),請重新複製")
    return value


def read_token() -> str:
    return _token(_read(config_path().with_name("site-token")))


def save_token(token: str) -> None:
    _write(config_path().with_name("site-token"), _token(token))


def forget_token() -> None:
    path = config_path().with_name("site-token")
    _check(path)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        raise SiteError("無法移除網站憑證") from None


def ownership_tag(*, create: bool = False) -> str:
    # Persist before the first POST so a lost response can be recovered without
    # adopting an unrelated Worker. This marker is not an API credential.
    path = config_path().with_name("site-owner")
    tag = _read(path)
    if tag is None and create:
        tag = "acg-" + secrets.token_hex(16)
        _write(path, tag)
    if not tag or not re.fullmatch("acg-[a-f0-9]{32}", tag):
        raise SiteError("找不到這台電腦建立網站的識別碼")
    return tag
