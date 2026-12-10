"""`acg apps`: give apps that cannot run acg (Muse) the same rules, skills and notebook."""

from .. import apps
from ..console import log_error, log_header, log_info, log_success, log_warn
from ..paths import ENTRYPOINT

USAGE = f"Usage: {ENTRYPOINT} apps [status | setup <app> | instructions <app>]  (app: {', '.join(apps.APPS)})"


def _repo() -> "str | None":
    repo = apps.repo_slug()
    if not repo:
        log_error("資料庫沒有 git 遠端(origin):app 只能從 GitHub 讀,沒有遠端就讀不到")
        return None
    return repo


def _status() -> int:
    log_header("Apps")
    present = apps.guide_path().is_file()
    log_info(f"導覽 memory/{apps.GUIDE_NAME}:{'已寫入' if present else '還沒寫入'}")
    if not present:
        log_info(f"設定:{ENTRYPOINT} apps setup muse")
    return 0


def _setup(app: str) -> int:
    repo = _repo()
    if repo is None:
        return 1
    changed = apps.write_guide(repo)
    if changed:
        log_success(f"已寫入 memory/{apps.GUIDE_NAME}")
    else:
        log_info(f"memory/{apps.GUIDE_NAME} 已是最新")
    log_info(f"推上去 app 才讀得到:{ENTRYPOINT} memory push(每晚自動上傳也會帶上)")
    log_warn(f"{app} 要能用 GitHub 讀 {repo}:在它的 GitHub 授權裡選這個 repo")
    print()
    log_info(f"把這句貼進 {app} 的自訂指示或記憶:")
    print(apps.instructions(app, repo))
    return 0


def run_apps(args: list[str]) -> int:
    if not args or args == ["status"]:
        return _status()
    if len(args) == 2 and args[0] in ("setup", "instructions") and args[1] in apps.APPS:
        if args[0] == "setup":
            return _setup(args[1])
        repo = _repo()
        if repo is None:
            return 1
        print(apps.instructions(args[1], repo))
        return 0
    log_error(USAGE)
    return 1
