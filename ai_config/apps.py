"""Apps that cannot run acg (Muse) read the data repository through their own GitHub access.

acg cannot push anything into such an app. It writes a guide into the
notebook, `memory/APPS.md`, which travels with every memory push, and prints
the one instruction the user pastes into the app so it reads that guide first.
"""

from pathlib import Path

from . import memory_paths

GUIDE_NAME = "APPS.md"
APPS = ("muse",)

_GUIDE = """# 給 app 的導覽(acg 產生,請勿手改)

這個 repo `{repo}` 是使用者的 AI 設定資料庫:每台電腦用 acg 同步規則、技能和共用記憶。
你是跑不了 acg 的 app(例如 Muse),把這裡當成使用者的另一台電腦:讀這裡的內容,
照著同樣的規則、偏好和記憶做事。

## 先讀什麼

1. `memory/MEMORY.md`:全域記憶索引。照索引讀 `memory/topics/` 裡相關的主題。
2. 談到某個專案時,讀 `memory/projects/<owner--repo>/MEMORY.md` 和它的 `topics/`;
   最近進度看 `memory/projects/<owner--repo>/journal/recent.md`。
3. `claude/CLAUDE.md`:全域規則(語言、溝通方式、工作習慣)。裡面講 git、Docker、herdr、
   acg 指令的段落是電腦上的做法;能照做的照做,做不到的就說做不到。
4. 技能:`claude/skills/<名稱>/SKILL.md`,全部都可以用。開頭的 description 說明什麼時候用。
   需要在電腦上執行的步驟(CLI、本機路徑)你跑不了時,照實說哪一步做不到,其餘照做。
   使用者想知道極限在哪,所以不要假裝做到。

## 電腦上的工具，在 app 上怎麼做

技能裡寫的是電腦上的做法。遇到這些步驟，用你自己的能力替代，替代不了才說做不到:

| 技能裡寫的 | 在 app 上 |
|---|---|
| `firecrawl-local`、`yt-dlp`、`defuddle` 抓網頁或影片說明 | 用你自己的瀏覽器或網頁讀取工具 |
| `gh api`、`git` 讀 GitHub | 用你的 GitHub 存取 |
| `acg`、`herdr`、`docker`、本機路徑(`~/...`)、寫檔、推送 | 做不到;說明是哪一步，請使用者到電腦上做 |
| 你自己有、電腦沒有的能力(例如生成影片) | 直接用，並說明是你做的 |

## 不要做的事

- 不讀 `memory/handoff/`:那是電腦上 session 之間交接用的。
- 看到像密碼、金鑰、token 的值,不要轉述或記下來。
- 不要寫入或推送這個 repo,除非使用者在當下明確要求。
- 不要用這裡的內容取代你自己的人設,只當成使用者的偏好與記憶。
"""

_INSTRUCTIONS = {
    "muse": (
        "對話開始、或談到使用者既有的工作、專案、偏好時,先用 GitHub 讀 repo {repo} 的 "
        "memory/APPS.md,照裡面的說明讀規則、記憶和技能,把那裡當成我的另一台電腦。"
        "不要寫入那個 repo,除非我當下明確要求。"
    ),
}


def repo_slug(data_dir: "Path | None" = None) -> str:
    """owner/repo of the data repository's origin, or "" when it has none."""
    url = memory_paths._git_output(data_dir or memory_paths.SCRIPT_DIR, "remote", "get-url", "origin")
    match = memory_paths._REMOTE_TAIL.search(url)
    return f"{match[1]}/{match[2]}" if match else ""


def guide_path() -> Path:
    return memory_paths.memory_dir() / GUIDE_NAME


def render_guide(repo: str) -> str:
    return _GUIDE.format(repo=repo)


def write_guide(repo: str) -> bool:
    """Write the guide into the notebook; False when it is already current."""
    path = guide_path()
    content = render_guide(repo)
    if path.is_file() and memory_paths._read_text(path) == content:
        return False
    memory_paths._write_text_atomic(path, content)
    return True


def instructions(app: str, repo: str) -> str:
    return _INSTRUCTIONS[app].format(repo=repo)
