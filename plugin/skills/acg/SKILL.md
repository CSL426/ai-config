---
name: acg
description: 用 acg 管理跨機器、跨工具(Claude Code、Codex、Antigravity)的 AI 設定、技能、共用記憶與工作線交接。使用者打 /acg 或 /acg <子指令> 時使用;也在使用者說「交接」「收工」「context 快滿了」「要 clear 了」「接手」「接著做」「上次做到哪」「同步設定」「把設定存起來」「分享技能給 Codex」「傳話給 Codex」「招小弟」「給 agy」「讓 agy 審」「讓 agy 修」「交給 Gemini」「交給 Codex 做」「交給 sonnet」「寫 spec 給小弟做」「切換 Codex 帳號」「昨晚排程有沒有跑成功」「誰在等我」時使用。
argument-hint: '[status|sync|save|share|skills|hooks|memory|keepalive|memguard|apps|autoupdate|repos|site|waiting|agents|msg|handoff|handoffs|pickup]'
allowed-tools: Read(~/.claude/plugins/cache/acg/**), Bash(acg status:*), Bash(ai-config status:*), Bash(acg hooks list), Bash(ai-config hooks list), Bash(acg memory status), Bash(ai-config memory status), Bash(acg memguard status), Bash(ai-config memguard status), Bash(acg memory handoff:*), Bash(ai-config memory handoff:*), Bash(acg keepalive status), Bash(ai-config keepalive status), Bash(acg autoupdate status), Bash(ai-config autoupdate status), Bash(acg memory autopush status), Bash(ai-config memory autopush status), Bash(acg repos list), Bash(ai-config repos list), Bash(acg site status), Bash(ai-config site status), Bash(acg waiting:*), Bash(ai-config waiting:*), Bash(acg msg list), Bash(ai-config msg list), Bash(acg agents list), Bash(ai-config agents list), Bash(acg skill), Bash(ai-config skill)
---

# acg

acg 是跨機器、跨工具的 AI 設定管理 CLI。私人資料庫是設定的來源;`apply` 把它部署到
各工具的家目錄,`push` 把本機的改動存回去。

全部工具的範圍也包含已安裝的 Herdr。用 `acg status --category herdr`、
`acg init --category herdr` 或 `acg apply --category herdr` 只處理 Herdr 的
設定檔、GitHub 外掛與各工具的 agent integration（`claude`、`codex` 各個 `CODEX_HOME` 及自動信任、`antigravity-cli`）。

使用者的引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）

第一個詞是子指令,其餘是它的引數。依子指令讀同一個 plugin 裡對應的做法檔,照著做。
那些檔也是選單上的 `/acg:<子指令>`（Codex 為 `acg:<子指令>`）;讀的時候略過開頭的 frontmatter,檔中的 `$ARGUMENTS`
指的是這裡子指令後面的引數:

| 子指令 | 做法 | 用途 |
| --- | --- | --- |
| `status` | `../status/SKILL.md` | 看這台設定與資料庫差在哪(唯讀) |
| `sync` | `../sync/SKILL.md` | 把資料庫的更新拉下來 |
| `save` | `../save/SKILL.md` | 收集這台的設定,審閱後提交並上傳 |
| `share` | `../share/SKILL.md` | 把 Claude 技能分享給 Codex 與 Antigravity |
| `skills` | `../skills/SKILL.md` | 專案自己的技能只寫一份,複製給 Claude |
| `hooks` | `../hooks/SKILL.md` | 管理本機與共用 hook，查看共用 hook 在 Codex 的信任狀態 |
| `memory` | `../memory/SKILL.md` | 查看共用記憶與 Remember 的安裝狀態 |
| `keepalive` | `../keepalive/SKILL.md` | 查用量視窗錨定設定 |
| `memguard` | `../memguard/SKILL.md` | 查記憶體看門狗的狀態與心跳 |
| `apps` | `../apps/SKILL.md` | 讓跑不了 acg 的 app(Muse)讀同一套規則、技能和共用記憶 |
| `autoupdate` | `../autoupdate/SKILL.md` | 查每晚排程:自動更新與記憶上傳的設定與昨晚結果 |
| `repos` | `../repos/SKILL.md` | 這台每晚同步哪些 git repo(例如知識庫)、上次結果、加入或移除 |
| `site` | `../site/SKILL.md` | 把共用記憶與知識庫做成只有自己能看的網站:預覽、上線、更新 |
| `waiting` | `../waiting/SKILL.md` | 列出停著等使用者回覆的 session,各自在問什麼 |
| `agents` | `../agents/SKILL.md` | 列出 herdr 窗格的 agent 與版本、安全重開舊版、招小弟、切換 Codex 帳號 |
| `msg` | `../msg/SKILL.md` | 傳話給 Codex 等其他正在跑的 session,或列出誰在線上 |
| `handoff` | `../handoff/SKILL.md` | 把這條工作線交接給下一個 session,或管理 context 提醒 |
| `handoffs` | `../handoffs/SKILL.md` | 列出這個專案還沒被接手的工作線 |
| `pickup` | `../pickup/SKILL.md` | 接手一條交接出來的工作線 |

沒給子指令時,依使用者的話判斷:說「交接」「收工」「要 clear 了」「要 new 了」是 `handoff`,
說「接手」「接著做」「上次做到哪」是 `pickup`，說「招小弟」或「切換 Codex 帳號」是 `agents`。
判斷不出來就把上表列給使用者選。

問題超出上表時(例如某個指令的旗標、同步規則、在新機器上安裝),執行 `acg skill`
讀完整的使用說明再回答。它隨 CLI 版本更新,比這裡的摘要準。

`apply`、`push`、`reset` 會改寫檔案或對外上傳,做之前先讓使用者看過要變的內容。
這個 plugin 只預先放行唯讀的指令和交接(`acg memory handoff`);其他會寫檔、上傳、刪除或重開 session
的指令都會跳 Claude Code 的權限確認,那就是使用者的同意。不要改用別的指令或旗標繞過這個確認。

`apply` 會先列出這次要裝的程式檔、hook、MCP 伺服器、外掛和放寬的權限。在這裡跑沒有終端機可以回答,
所以它什麼都不寫,只印清單和 `--accept <代碼>`。把清單給使用者看,他同意了才加上代碼重跑;
不要自己加,`--yes` 也不會替他回答。`acg project` 和 `acg hooks sync` 也一樣。

apply Codex 時,`~/.codex/AGENTS.md` 會被改成連到 `~/.claude/CLAUDE.md` 的連結,讓兩邊共用
同一份指示;`CLAUDE.md` 有還沒推的修改時照舊複製,並提示先 apply claude。連結建不起來
(Windows 沒開開發人員模式)也照舊複製,輸出會附上手動建連結的指令,可以交給使用者或
在他同意後代跑。

`acg apply agy` 套用設定時會在 `~/.gemini/config/rules/acg-global.md` 引入
`~/.claude/CLAUDE.md`。之後修改全域規則，開新會話就會讀到。agy 會截斷超過
24,000 bytes 的尾端內容，請用 `acg status agy` 檢查。
