"""`acg site`: shared memory and note folders as a website only its owner can open."""

import getpass
import sys
from pathlib import Path

from .. import site_build, site_config, site_preview, site_publish
from ..console import log_error, log_header, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

USAGE = (
    "Usage: {entry} site [status | build [--out <資料夾>] | preview [--port N] | setup <email> [--account <id>]"
    " | add <資料夾> [名稱] | remove <名稱> | publish [--if-changed] | down]"
)
MEMORY_LABEL = "memory"


def assets_dir() -> Path:
    """The reader's files, in a source checkout or unpacked by PyInstaller."""
    bundle = getattr(sys, "_MEIPASS", "")
    if bundle and (Path(bundle) / "site_assets" / "index.html").is_file():
        return Path(bundle) / "site_assets"
    return Path(__file__).resolve().parents[1] / "site_assets"


def _output_dir() -> Path:
    return site_config.config_path().with_name("site")


def _sources(config: site_config.SiteConfig) -> "list[site_build.Source]":
    from ..memory_paths import memory_dir

    found = [site_build.Source(MEMORY_LABEL, memory_dir())] if memory_dir().is_dir() else []
    for item in config.sources:
        root = Path(item["path"])
        if not root.is_dir():
            # 少一個來源就上傳,等於把那些頁面從網站上刪掉
            raise site_config.SiteError(
                f"找不到筆記資料夾 {root};搬走了就先 {ENTRYPOINT} site remove {item['label']}"
            )
        found.append(site_build.Source(item["label"], root))
    if not found:
        raise site_config.SiteError(f"沒有可以放的筆記;先啟用共用記憶,或 {ENTRYPOINT} site add <資料夾>")
    return found


def _build(out: "Path | None" = None) -> "tuple[Path, site_build.BuildResult]":
    target = out or _output_dir()
    target.parent.mkdir(parents=True, exist_ok=True)
    result = site_build.build(target, _sources(site_config.load()), assets=assets_dir())
    log_success(
        f"共 {result.pages} 篇:筆記 {result.counts.get('note', 0)}、交接 {result.counts.get('handoff', 0)}、"
        f"工作日誌 {result.counts.get('journal', 0)}"
    )
    if result.withheld:
        log_warn(f"{len(result.withheld)} 篇沒有放:疑似含憑證,或讀不出來")
        for path in result.withheld:
            print(f"    {path}")
    return target, result


def _status() -> int:
    from .. import nightly

    config = site_config.load()
    log_header("Site")
    log_info(f"來源:共用記憶{''.join('、' + item['label'] for item in config.sources)}")
    if not config.ready:
        log_info(f"還沒上線;先看樣子:{ENTRYPOINT} site preview,上線:{ENTRYPOINT} site setup <你的 email>")
        return 0
    log_success(f"網址:{config.url}(只有 {config.owner_email} 能登入)")
    log_info(f"上次上傳:{config.last_publish or '還沒上傳過筆記'}")
    if nightly.enabled("site"):
        log_success("每晚排程會在筆記有變動時更新網站")
    else:
        log_warn(f"每晚排程沒開;{ENTRYPOINT} site publish 會重新打開")
    return 0


def _preview(port: int) -> int:
    root, _result = _build()
    made, url = site_preview.server(root, port)
    log_info(f"只有這台機器打得開,Ctrl+C 結束:{url}")
    sys.stdout.flush()
    with made:
        try:
            made.serve_forever()
        except KeyboardInterrupt:
            print()
    return 0


def _setup(email: str, account: str) -> int:
    prompt = "貼上 Cloudflare API token(不會顯示):"
    typed = getpass.getpass(prompt) if sys.stdin.isatty() else sys.stdin.readline()
    # 有些終端貼上時會在前後夾這對標記,看不到,卻會讓好的 token 變成無效
    token = typed.replace("\x1b[200~", "").replace("\x1b[201~", "").strip()
    if token:
        site_config.save_token(token)
        log_info(f"收到 {len(token)} 個字元的 token,正在檢查 Cloudflare 帳號")
    else:
        log_warn("沒有收到 token;改用這台之前存的")
    config = site_publish.setup(email, account_id=account)
    log_success(f"網站已建好,沒登入的人打不開:{config.url}")
    log_info(f"裡面還沒有筆記;放上去:{ENTRYPOINT} site publish")
    return 0


def _publish(only_if_changed: bool) -> int:
    from .. import nightly

    config = site_config.load()
    if not config.ready:
        raise site_config.SiteError(f"網站還沒建;先執行 {ENTRYPOINT} site setup <你的 email>")
    root, result = _build()
    if only_if_changed and result.digest == config.last_digest:
        # 沒東西要傳也要確認門還鎖著
        site_publish.check()
        log_info("筆記沒有變動,不用上傳")
        return 0
    log_success(f"已更新:{site_publish.publish(root, result.digest)}")
    if not nightly.enabled("site"):
        for line in nightly.turn_on("site"):
            log_info(line)
    return 0


def _add(path: str, label: str) -> int:
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise site_config.SiteError(f"找不到資料夾 {root}")
    name = label or root.name
    config = site_config.load()
    if name == MEMORY_LABEL or any(item["label"] == name for item in config.sources):
        raise site_config.SiteError(f"已經有叫 {name} 的來源;換個名稱:{ENTRYPOINT} site add {root} <名稱>")
    config.sources.append({"label": name, "path": str(root)})
    site_config.save(config)
    log_success(f"已加入 {name}:{root}")
    return 0


def _remove(label: str) -> int:
    config = site_config.load()
    kept = [item for item in config.sources if item["label"] != label]
    if len(kept) == len(config.sources):
        raise site_config.SiteError(f"沒有叫 {label} 的來源")
    config.sources = kept
    site_config.save(config)
    log_success(f"已移除 {label}(資料夾沒動);下次上傳時會從網站消失")
    return 0


def _down() -> int:
    from .. import nightly

    site_publish.take_down()
    if nightly.enabled("site"):
        for line in nightly.turn_off("site"):
            log_info(line)
    log_success("網站已從 Cloudflare 刪除;本機的筆記沒動")
    return 0


def _option(rest: "list[str]", name: str) -> "str | None":
    """The value of `name` when it is the only thing given, '' when nothing was; None is a usage error."""
    if not rest:
        return ""
    return rest[1] if len(rest) == 2 and rest[0] == name and rest[1] else None


def _dispatch(action: str, rest: "list[str]") -> "int | None":
    if action == "status" and not rest:
        return _status()
    if action == "build" and (out := _option(rest, "--out")) is not None:
        root, _result = _build(Path(out).expanduser().absolute() if out else None)
        log_info(f"輸出在 {root}")
        return 0
    if action == "preview" and (port := _option(rest, "--port")) is not None and (not port or port.isdecimal()):
        return _preview(int(port or 0))
    if action == "setup" and rest and "@" in rest[0] and (account := _option(rest[1:], "--account")) is not None:
        return _setup(rest[0], account)
    if action == "add" and len(rest) in (1, 2):
        return _add(rest[0], rest[1] if len(rest) == 2 else "")
    if action == "remove" and len(rest) == 1:
        return _remove(rest[0])
    if action == "publish" and rest in ([], ["--if-changed"]):
        return _publish(bool(rest))
    if action == "down" and not rest:
        return _down()
    return None


def run_site(args: "list[str]") -> int:
    if args and args[0] in {"--help", "-h"}:
        log_info(USAGE.format(entry=ENTRYPOINT))
        return 0
    try:
        code = _dispatch(args[0] if args else "status", args[1:])
    except (site_config.SiteError, OSError, ValueError, OverflowError) as exc:
        log_error(str(exc))
        return 1
    if code is None:
        log_error(USAGE.format(entry=ENTRYPOINT))
        return 1
    return code
