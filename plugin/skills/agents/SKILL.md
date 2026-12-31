---
name: agents
description: 管理本機 herdr 窗格裡的 Claude、Codex、Antigravity：列出版本與狀態、工具更新後安全重開舊版窗格、招小弟派工、封存拋棄式 Codex 對話，在 Codex 額度用完時切換帳號，或設定同一台電腦的多個 Antigravity 帳號
argument-hint: '[list | restart <窗格> | restart --stale [--dry-run] | restart <窗格>... --handoff [--model <id>] [--effort <level>] [--dry-run] | reload-plugins [--dry-run] [--wait] | rc [status|enable|disable] | spawn | send | keep | close | reopen | switch-account | agy-accounts | prune-merged [--repo <dir>] [--yes] | tidy [--dry-run | --yes]]'
disable-model-invocation: true
allowed-tools: Bash(acg agents list), Bash(ai-config agents list), Bash(acg agents rc status), Bash(ai-config agents rc status), Bash(acg agents tidy --dry-run), Bash(ai-config agents tidy --dry-run)
---

# agents：本機 herdr 窗格裡的 agent

`acg agents` 管理本機 herdr 裡跑著的 Claude Code、Codex 與 Antigravity 窗格。

## 列出目前窗格

```
acg agents list
```

唯讀，不對任何窗格打字。會列出每個支援窗格的：窗格 id、窗格名稱（pane label）、種類、
session id（讀不到顯示 `-`）、執行中版本、已安裝版本、是否舊版（`yes`／`no`／`?`）與狀態。

窗格裡的 session 自己也會知道:Linux 上每次 SessionStart(`/clear`、壓縮、resume)若這格跑的不是裝好的那版,
hook 會說一行,建議 `acg agents restart <窗格>` 或交接後重開;判斷不了就不說。收到時轉告使用者,不要自己重開。

## 安全重開舊版或指定窗格

先用 `--dry-run` 確認會動哪些窗格與重開指令，獲得使用者確認後再實際執行：

```
acg agents restart --stale --dry-run
acg agents restart --stale
acg agents restart <窗格>
```

安全規則：

- 只重開連續兩次確認為 `idle` 且輸入框空白的窗格；`working`、`blocked` 或輸入框有草稿的窗格會略過並列出原因，草稿會印出第一行。Antigravity 會把自己的 log 印進輸入框，所以判斷前先讓它重畫一次（真的草稿會留著）。
- 原地送 `/exit` 等 shell 回到提示，再用各家的 resume 指令在同一窗格接回原本的對話（Claude 若原本有 `bridgeSessionId` 或已開啟 `acg agents rc enable` 會加 `--rc`；Codex 會保留原行程的 `CODEX_HOME` 與 `CODEX_SQLITE_HOME` 並以 `command codex` 繞過 shell 函式；Antigravity 用 `agy --conversation=<id>`）。
- Claude 狀態列顯示還有背景工作時不會打 `/exit`，每分鐘看一次、最多等 30 分鐘，做完才重開；還沒做完就略過，背景工作不會被停掉。
- 重開後驗證 session id 相同（Claude 有 `--rc` 時同時驗證 `bridgeSessionId` 與畫面上的 `remote-control is active`）且回到 `idle`；失敗自動重試一次，再失敗會寫進 hook log、送 herdr 通知並記下 SessionStart 提醒，且若窗格變成空 shell 會再打一次 resume，絕不留空 shell。
- 如果目標包含目前正在跑這則指令的窗格（`HERDR_PANE_ID`），會改排到背景程序等這一輪結束後再重開，避免 `/exit` 把進行中的 `acg` 殺掉。
- Codex 窗格在 `/exit` 前先打 `/status` 讀出這一格自己的 thread，離開時再比對 Codex 印出的 id；herdr 給 Codex 的 session 值可能是別格的，不拿來決定接回哪一段。
- 重試前若窗格裡的 agent 停在確認畫面、正在忙或還在啟動，就不再打字；herdr 沒回應不算 agent 已離開。
- 從確認身分到接回驗證都握著這一格的鎖，這段期間對同一格的 `acg msg`、`agents send`、交接清空、換帳號都會被拒絕。
- 每晚的 `--stale` 只在剩下的時間夠一格最壞情況時才開始重開下一格，不會在 `/exit` 與接回之間被砍掉。
- 沒有 `/proc` 的系統（macOS、原生 Windows）改由 herdr 前景行程資訊與原生執行檔查詢判斷舊版；Claude 只要 herdr 能確認前景行程與獨立 shell、且讀得到 `~/.claude/sessions/<pid>.json`，仍可安全重開；Codex（讀不到 `CODEX_HOME`／`CODEX_SQLITE_HOME`）與 Antigravity（讀不到即時 presence lock）則會明確說明缺的資訊並略過。
- 若要在每晚自動更新後自動重開舊版窗格，使用者可開啟 `acg autoupdate restart-sessions enable`（預設關閉）。

## 清空多個窗格並換模型

使用者要好幾格 Claude 都清空、換模型或調 effort 再接著做時：

1. 先用 `acg msg send <窗格>` 請每一格寫交接（只寫，不要自己 restart），等它們停下。
2. 預覽，獲得使用者確認後再實際執行；`--model`、`--effort` 可省略：

```
acg agents restart <窗格> <窗格> ... --handoff --model <模型 id> --effort high --dry-run
acg agents restart <窗格> <窗格> ... --handoff --model <模型 id> --effort high
```

每格依序是清空、`/model`、`/effort`、接手，前一步確認了才做下一步。下列窗格會略過並說明原因，不會等：忙碌、輸入框有草稿、
還有背景工作、這段對話沒寫交接、交接之後又有新進度（新訊息、skill，或同一輪繼續用工具；`acg msg` 回報不算）、不是 Claude、目前所在的窗格（那格用 `acg memory handoff restart`）。
模型或 effort 沒生效的那格停在空對話、交接保留，會列為失敗；把原因告訴使用者。

## 重新載入閒置窗格的 plugin

acg plugin 更新成新版後，可讓本機 herdr 裡所有閒置且輸入框空白的窗格重新載入最新 plugin，並通知忙碌中或有草稿的窗格：

```
acg agents reload-plugins --dry-run
acg agents reload-plugins
acg agents reload-plugins --wait
```

安全規則：

- 閒置且輸入框空白的窗格：Claude Code 透過 `pane_driver` 原地送出 `/reload-plugins`（不需重開，沒有 `/proc` 的 macOS／原生 Windows 也能運作）；Codex 與 Antigravity 沒有熱重載，改走 `acg agents restart` 原地重開並接回同一段對話（沒有 `/proc` 時明確略過）。
- 忙碌中（`working`）或輸入框有草稿的窗格：不直接略過，改為排程等待它停下且輸入框空白後（預設開背景程序、加 `--wait` 則在前景等，上限 30 分鐘），Claude 直接送 `/reload-plugins`；Codex 與 Antigravity 走 `acg msg` 的 herdr 路徑送出通知，請它告知使用者重開或執行 `acg agents restart <窗格>`。超過 30 分鐘仍未閒置或仍有草稿會寫進排程結果（`autoupdate-last.json`）。
- 停在確認畫面（`blocked`）以及呼叫者自己所在的窗格（`HERDR_PANE_ID`），一律略過並列出原因；所有打字都走 `pane_driver` 並遵守窗格鎖。
- 若要在 `acg update` 或每晚自動更新實際把 plugin 換成新版後自動執行，使用者可開啟 `acg autoupdate reload-plugins enable`（預設關閉；plugin 版本沒變不會觸發）。

## herdr 裡的 Claude 自動開 Remote Control

```
acg agents rc status
acg agents rc enable
acg agents rc disable
```

預設關閉；設定存在資料 repo 的 `claude/remote-control.json`（`remote_control: always`，不改動 Claude 執行中的 `~/.claude.json`），可用 `acg push claude` 同步到其他機器。桌面 app 的自動化頁也有同一個開關。開啟後：

- Claude 在 herdr 窗格啟動或被 herdr 重開機接回時，若 `~/.claude/sessions/<pid>.json` 沒有 `bridgeSessionId`，`SessionStart` hook（需已裝 `memory-entry` hook）會用背景排程等這一輪結束、輸入框空白後對自己窗格送 `/remote-control`（每個窗格實例最多排一次），並確認畫面出現 `remote-control is active`，沒出現則寫入 hook log 與送出 herdr 通知。
- `acg agents restart` 重開 Claude 窗格時一律帶 `--rc`（不只原本已有 `bridgeSessionId` 的窗格）。

## 招小弟

把工作交給另一個 agent（小弟）做：判斷值不值得、選誰、寫交辦、派出、交回後驗收。小弟是 Codex、agy 或 Claude 子代理都適用。

### 先判斷要不要交出去

交出去有固定成本：寫交辦、等、交回後審。

- **自己做**：幾行到一兩個檔、改法已想清楚、做錯很好改。
- **交出去**：多個檔、要寫一批測試，而且改法可以事先寫死；或需要另一家模型的審查。
- **不要交**：要邊查邊改方向的除錯；使用者還沒拍板的決定；要跟使用者來回確認的事。
- **不交給低一階的模型**：安全邊界（權限、路徑、憑證）、資料寫入或遷移、審查——用最強的模型或自己做。

交辦寫不出明確的「要做的」與「驗收條件」，就是還沒想清楚，先自己查到能寫為止。

### 選誰做

| 小弟 | 適合 |
|---|---|
| Codex | 純程式實作與測試、大型多檔改動、想讓另一家模型寫 |
| agy（Gemini） | 審查或第二意見、第三家模型、Claude 與 Codex 額度都吃緊時 |
| Claude 子代理 | 唯讀研究；要用到這邊的技能、記憶或 MCP；要來回修幾輪 |

在 herdr 裡（`HERDR_PANE_ID` 有值）一律優先用同分頁看得到的窗格，使用者才看得到過程；不在 herdr 裡才用背景執行
（`codex exec`、`agy -p`，都在小弟自己的 worktree 或唯讀副本目錄裡跑）。

### 派出

1. 自己先開好 worktree：修改給 `git worktree add -b <分支> .worktree/<名稱> <base>`，審查給唯讀副本
   `git worktree add --detach .worktree/<名稱> <base>`。不要讓小弟改共用分支的 worktree。
2. 在老大的 herdr 窗格內執行 `acg agents spawn <codex|agy|claude> --name "<任務名稱>" --cwd .worktree/<名稱> --brief <交辦檔>`。Codex 和 Claude 可加 `--model <id>`、`--effort <level>`。
   簡短任務也可以用 `--prompt <文字>`。同分頁有閒置、非舊版且沒有待辦的小弟時，CLI 會先列出來讓你選沿用。每頁約 4～6 格，
   已有 5 格時會在同 workspace 開新分頁。任務標籤最多 12 字；省略 `--name` 時 `--brief` 取交辦檔檔名。啟動失敗會關閉剛建立的窗格。
3. 沿用的小弟用 `acg msg send <窗格> "讀交辦檔 <路徑> 照做，做完用 acg msg send <老大窗格> 回報"`。直接在空白輸入框送字用
   `acg agents send <窗格> "<文字>"`。遇到 Codex 的 Hooks need review 請使用者審查，不要代按；錯誤訊息會寫是哪個帳號、哪個外掛或 hook。
4. 跟使用者說交給誰、交辦在哪、預計回來什麼，然後繼續別的事。不要輪詢；小弟會用 `acg msg send` 回報到你的窗格。
5. 小弟預設是一次性的：用 `acg msg` 回報後再閒置 10 分鐘，窗格會自動關掉，不用你收。要追問就直接傳訊息，會重新計時；
   會長期用的，開的時候加 `--keep`，或之後用 `acg agents keep <窗格>`。忙碌時不會關。有草稿、回報後又有新進度、Claude 還有
   背景指令，或工作目錄多了沒提交的修改時也不關，會傳訊息告訴你一次；停下來卻沒回報（例如額度用完）也會，收到就決定要接手、改派還是關掉。
   關掉的用 `acg agents reopen` 列出來，`acg agents reopen <id>` 接回。小弟一律用 `acg agents spawn` 開，
   並用 `--name` 寫這次的任務。自己切的窗格，acg 會在同分頁的 Claude 開始新對話或 `/clear` 時收進來看管：沒名字的補上名字，
   閒置 1 小時傳訊息告訴你，你收到後再閒置 8 小時、而且對話接得回來才關。收到訊息就決定：不用了 `acg agents close <窗格>`，要留 `acg agents keep <窗格>`。
6. 不想等就用 `acg agents close <窗格>` 立刻關掉 acg 開的窗格（herdr 重開恢復後若 `terminal_id` 變動，會改用幫手專屬的 `helper-<hash>` 名稱確認擁有權；可驗證的 Codex thread 會一併封存），用
   `acg agents remove-worktree <worktree>` 刪 worktree（它會先確認沒有窗格停在裡面；不要直接 `git worktree remove`）。

批次清理已合併的 worktree 和本機分支時，先跑 `acg agents prune-merged` 預覽，可用 `--repo <dir>` 指定專案。
預覽不抓取 Git 物件或更新索引。用目前登入的 gh 查 github.com，分支名稱與尾端 SHA 都須符合已合併 PR 的 head，且合併 commit 仍在該 PR 的長期目標分支上。
長期分支（預設分支、main、master、dev、develop）、主 checkout、detached、open PR 的 head（含同 SHA）與 base 都保留。
也保留目前目錄、`--repo`、herdr 窗格或 Linux 行程所在的 worktree，以及有鎖定、改動、隱藏索引標記、巢狀 worktree、.gitmodules 或非快取 ignored 檔（含 build、dist）的 worktree。
任何 worktree 有 Git 操作進行中、盤點不可靠或查詢失敗時中止。
確認清單後才加 `--yes`。不刪遠端分支，記下輸出的完整 SHA，物件還在時可用 `git branch <名稱> <SHA>` 還原。

### 交辦檔怎麼寫

寫到 scratchpad，要自足（小弟看不到你的對話）。固定這幾段：

1. **背景**：repo、工作目錄、分支與 base commit、相關檔案與函式、現況、為什麼要改。已知問題照列，推測不要寫成事實。
2. **要做的**：每一項的做法由老大先定好（介面、資料格式、錯誤時的退路、要保留的既有行為、接受的副作用），不讓它自己決定設計。
   審查則寫範圍（`git diff <base> -- <路徑>`，太大就照功能切包）與要查的方向，不給結論、不說別的審查者怎麼看，要求每個發現附
   「檔案:行號、觸發情境、實際 vs 預期」，沒重現的標「推測」。
3. **測試**：要驗行為不驗實作。併發用多執行緒或延遲的 promise 重現順序；時間用注入的 `now`；版面用 Playwright 在實際寬度量。
   重寫、移植、重構這類「行為要完全一樣」的任務，先錄真實輸入輸出當標準答案，**留約五分之一不放進交辦**，交回後用留下的那份驗。
   寫明哪些既有測試必須繼續過；不准新增套件。改回傳值、參數或提早 return 時要列出所有呼叫端。
4. **驗證**：交回前要跑的完整測試、型別檢查、`git diff --check` 等指令。
5. **文件**：照專案規則要同步更新的地方。
6. **規則**：只在指定的 worktree 改；不 push、不 stash、不重啟服務；commit 與否寫明。不能碰使用者真實的資料目錄
   （家目錄設定、共用記憶、資料庫、正式站資料）——要改檔或刪檔的實驗一律在 scratchpad 建假的 HOME 與資料目錄，
   而且工具自己的資料路徑也要指到假的（只隔離 HOME 不夠，曾因此在真實資料上執行刪除）。回報格式與長度寫明。

### 交回之後：驗收、小修或退件

回報不算驗證。照順序做：讀 diff 並用 `git status` 確認只改了該改的；對照交辦逐項檢查（特別是要保留的行為與錯誤退路）；
自己 grep 被改函式的所有呼叫端；只斷言 mock 次數或內部欄位的測試不算重現；自己重跑完整測試與 build；照專案規則做端對端驗證。

- **收下**：全部符合，照專案流程合併。
- **自己小修**：漏一個邊界情況、命名、文件少一句這類小而清楚的問題，直接改，回報時寫明哪些是你補的。
- **退件**：設計做錯、漏掉整項、測試沒重現情境、改的範圍超出交辦。把具體問題（檔案:行號、哪一條沒做到）交回原小弟在原
  worktree 修。同一件事退兩次還不對，就自己接手。

回報給使用者時，分開寫「它做對的」「我補的」「還沒驗的」。

### 交給 agy（Antigravity／Gemini）時

- 條款允許別的 agent 派工給**沒改過的** agy（herdr 窗格裡的互動式 agy，或 headless 的 `agy -p`）；判斷法是「拿掉外層，
  agy 自己還能把事做完」。禁止讀或轉用它的 OAuth token、改它、把它當純模型代理、多人共用額度。
- agy 寫檔**不會先問**（`--sandbox` 只限終端機指令），所以審查一定給唯讀副本，回來用 `git status` 確認副本沒被改。
- 不在 herdr 裡時，在副本或 worktree 目錄跑 `agy -p "$(cat <交辦檔>)" --print-timeout 900s > <回報檔> 2>&1`。
- agy 也能選 Claude 模型，但額度很少；需要多一位審查者時才用。

Codex 顯示額度用完且本機有另一個帳號時，用 `acg agents switch-account <窗格>`。它依 keepalive 的用量紀錄選帳號，`/exit` 前先用 `/status` 確認 thread，等舊的 Codex 離開並比對它印出的 id，在同一窗格接回原 thread，再確認 ID。舊的 Codex 離開後任何一步失敗、窗格又回到空 shell 時，會用原帳號把同一段對話接回。沒有 `/proc` 的系統（macOS、原生 Windows）讀不到 Codex 行程的 `CODEX_HOME`／`CODEX_SQLITE_HOME`，不換帳號。

這件事也會自動做：有兩個以上 Codex 帳號又有 `/proc` 的機器，`apply` 會替 Codex 裝內建的 `PostModelRequest` hook(`acg-quota-codex`)。額度用完時 Codex 不會觸發 `Stop`,但這個事件帶著錯誤訊息；是額度用完，就依對話 id 找到窗格，背景等這一輪結束、照上面的流程換帳號，再打「繼續」接著做。換之前先用 `/status` 確認窗格裡還是撞到上限的那段對話。同一格 15 分鐘內又撞到上限就不再換(可能每個帳號都用完、或額度紀錄過期);沒做成的(包括找不到窗格)都記進 hook 記錄並發 herdr 通知。只裝在 Codex 0.177 以上。

## Antigravity 用兩個以上的帳號

使用者要在同一台電腦用另一個 Antigravity 帳號時（名稱自己取，例如 `csl`、`set`）：

```
acg agents agy-accounts setup --original <現在的帳號> --add <另一個帳號> --default <直接打 agy 時用哪個>
acg agents agy-accounts
acg agents agy-accounts remove
```

- 設定後開新的終端機，`agy <名稱>` 選帳號，直接打 `agy` 是預設的那個。新帳號第一次要由使用者自己登入。
- 只有登入各自一份，設定、技能、外掛、MCP 和對話都共用，一個帳號開的對話另一個可以接。名稱只記在這台，不同步。
- 不帶參數會列出每個帳號和額度；`remove` 拿掉名稱和函式，登入會留著。
- 招小弟指定帳號用 `acg agents spawn agy --account <名稱>`。重開窗格、交接清空、`reopen` 都會留在原本的帳號；沒有 `/proc` 的系統（macOS、原生 Windows）分不出窗格用哪個帳號，有兩個以上帳號時不重開 agy 窗格。keepalive 每個帳號各喚醒一次。
- 用哪個帳號由老大看額度決定（使用者 2026-12-24 同意）：招 agy 小弟前、或小弟額度用完時，先看 `acg agents agy-accounts` 的額度，選剩比較多的那個；已經開著的窗格用 `acg agents switch-account <窗格> --account <名稱>` 換，對話會接著走。換了要告訴使用者。
- acg 不會像 Codex 那樣在背景自己換。Google 仍可能把頻繁切換當成避開額度而停權，所以工作需要才換，不要每件事都輪流。
- 說「登入存在整台機器共用的地方」而沒有啟動，代表這版 agy 分不開帳號，照實告訴使用者，不要繞過。

## 封存拋棄式 Codex 對話

```
acg agents tidy
acg agents tidy --dry-run
acg agents tidy --yes
```

前兩個指令只預覽。若只想處理最近 N 小時沒有寫入的對話，加 `--older-than-hours N`。加 `--yes` 才會跨本機 Codex home 封存從暫存目錄或已移除的 `.worktree/<名稱>` 啟動的對話。正在使用的 thread 會略過，每個 ID 最多封存一次。需要 `/proc`（沒有 `/proc` 的平台會在每晚排程自動略過）與 Codex 0.174 以上，可用原封存帳號的 `codex unarchive <id>` 還原。

引數：`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
