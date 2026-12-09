---
name: agents
description: 管理本機 herdr 窗格裡的 Claude、Codex、Antigravity：列出版本與狀態、工具更新後安全重開舊版窗格、招小弟派工、封存拋棄式 Codex 對話，或在 Codex 額度用完時切換帳號
argument-hint: '[list | restart <窗格> | restart --stale [--dry-run] | rc [status|enable|disable] | spawn | send | close | switch-account | tidy [--dry-run | --yes]]'
disable-model-invocation: true
allowed-tools: Bash(acg agents list), Bash(ai-config agents list), Bash(acg agents restart:*), Bash(ai-config agents restart:*), Bash(acg agents rc status), Bash(ai-config agents rc status), Bash(acg agents tidy), Bash(acg agents tidy --dry-run), Bash(ai-config agents tidy), Bash(ai-config agents tidy --dry-run)
---

# agents：本機 herdr 窗格裡的 agent

`acg agents` 管理本機 herdr 裡跑著的 Claude Code、Codex 與 Antigravity 窗格。

## 列出目前窗格

```
acg agents list
```

唯讀，不對任何窗格打字。會列出每個支援窗格的：窗格 id、窗格名稱（pane label）、種類、
session id（讀不到顯示 `-`）、執行中版本、已安裝版本、是否舊版（`yes`／`no`／`?`）與狀態。

## 安全重開舊版或指定窗格

先用 `--dry-run` 確認會動哪些窗格與重開指令，獲得使用者確認後再實際執行：

```
acg agents restart --stale --dry-run
acg agents restart --stale
acg agents restart <窗格>
```

安全規則：

- 只重開連續兩次確認為 `idle` 且輸入框空白的窗格；`working`、`blocked` 或輸入框有草稿的窗格會略過並列出原因。
- 原地送 `/exit` 等 shell 回到提示，再用各家的 resume 指令在同一窗格接回原本的對話（Claude 若原本有 `bridgeSessionId` 或已開啟 `acg agents rc enable` 會加 `--rc`；Codex 會保留原行程的 `CODEX_HOME` 與 `CODEX_SQLITE_HOME` 並以 `command codex` 繞過 shell 函式；Antigravity 用 `agy --conversation=<id>`）。
- 重開後驗證 session id 相同（Claude 有 `--rc` 時同時驗證 `bridgeSessionId` 與畫面上的 `remote-control is active`）且回到 `idle`；失敗自動重試一次，再失敗會寫進 hook log、送 herdr 通知並記下 SessionStart 提醒，且若窗格變成空 shell 會再打一次 resume，絕不留空 shell。
- 如果目標包含目前正在跑這則指令的窗格（`HERDR_PANE_ID`），會改排到背景程序等這一輪結束後再重開，避免 `/exit` 把進行中的 `acg` 殺掉。
- Codex 窗格在 `/exit` 前先打 `/status` 讀出這一格自己的 thread，離開時再比對 Codex 印出的 id；herdr 給 Codex 的 session 值可能是別格的，不拿來決定接回哪一段。
- 重試前若窗格裡的 agent 停在確認畫面、正在忙或還在啟動，就不再打字；herdr 沒回應不算 agent 已離開。
- 從確認身分到接回驗證都握著這一格的鎖，這段期間對同一格的 `acg msg`、`agents send`、交接清空、換帳號都會被拒絕。
- 每晚的 `--stale` 只在剩下的時間夠一格最壞情況時才開始重開下一格，不會在 `/exit` 與接回之間被砍掉。
- 沒有 `/proc` 的系統（原生 Windows）不重開：確認不了行程、帳號與遠端控制。
- 若要在每晚自動更新後自動重開舊版窗格，使用者可開啟 `acg autoupdate restart-sessions enable`（預設關閉）。

## herdr 裡的 Claude 自動開 Remote Control

```
acg agents rc status
acg agents rc enable
acg agents rc disable
```

預設關閉；設定存在資料 repo 的 `claude/remote-control.json`（`remote_control: always`，不改動 Claude 執行中的 `~/.claude.json`），可用 `acg push claude` 同步到其他機器。開啟後：

- Claude 在 herdr 窗格啟動或被 herdr 重開機接回時，若 `~/.claude/sessions/<pid>.json` 沒有 `bridgeSessionId`，`SessionStart` hook（需已裝 `memory-entry` hook）會用背景排程等這一輪結束、輸入框空白後對自己窗格送 `/remote-control`（每個窗格實例最多排一次），並確認畫面出現 `remote-control is active`，沒出現則寫入 hook log 與送出 herdr 通知。
- `acg agents restart` 重開 Claude 窗格時一律帶 `--rc`（不只原本已有 `bridgeSessionId` 的窗格）。

## 招小弟

有一塊可以獨立交付的實作時找 Codex。需要審查或第二意見時找 Antigravity。Claude 子代理適合唯讀研究。

1. 寫一份能獨立閱讀的交辦檔，列出目標、背景、檔案範圍、驗收方式、是否允許提交，以及回報格式。需要改程式時，給每個幫手一個放在專案 `.worktree/` 下的獨立 worktree。
2. 在老大的 herdr 窗格內執行 `acg agents spawn codex --name "<任務名稱>" --cwd .worktree/<名稱> --brief <交辦檔>`。簡短任務也可以用 `--prompt <文字>`。同分頁有閒置且沒有待接交接的幫手時，先確認現有工作目錄及對話適不適合沿用。每頁維持約 4～6 格，CLI 在已有 5 格時會在同 workspace 開新分頁。
   任務標籤最多 12 字。省略 `--name` 時，`--brief` 取交辦檔檔名。啟動失敗會關閉剛建立的窗格。
3. 沿用的幫手若已獲使用者授權接收老大派工，用 `acg msg send <幫手窗格> "<任務>"`。需要直接在空白輸入框送出文字時用 `acg agents send <幫手窗格> "<文字>"`，它會連同任務更新 acg 建立的窗格標籤。遇到 Codex 的 Hooks need review，請使用者審查。
4. 幫手完成後用 `acg msg send <老大窗格> "<結果、驗證與未確認事項>"` 回報。老大讀 diff、重跑驗證、確認發現後才收下結果。
5. 用 `acg agents close <幫手窗格>` 關閉這個流程建立的窗格。可從 rollout 驗證的 Codex thread 會在窗格關閉後封存。移除 worktree 用 `acg agents remove-worktree <worktree>`，它會先確認沒有 herdr 窗格停在裡面；不要直接 `git worktree remove`。

### 交辦檔怎麼寫

寫到 scratchpad，要自足（小弟看不到你的對話）。

- **審查（只讀）**：範圍用 `git diff <base> -- <路徑>` 寫清楚，有未提交的改動時用工作目錄對 base；太大（約 30 個檔或
  3000 行以上）就照功能切包，一包一份。只給程式碼與要查的方向，不給結論、不說別的審查者怎麼看。每個發現要附
  「檔案:行號、觸發情境、實際 vs 預期」，沒重現的標「推測」。給唯讀副本（`git worktree add --detach`），不改檔、不 commit。
- **修改**：先開好它自己的 `.worktree/<名稱>` 與分支，交辦寫明只在那裡改、不准動哪些檔案、不要 stash 或重啟服務。
  做法由老大先定好再交，不讓它自己決定修法。測試要驗行為不驗實作（版面用 Playwright 在實際寬度量；競態用延遲的
  promise 重現）。改回傳值、參數、提早 return 時要列出所有呼叫端。寫明收尾要跑的完整測試，回報每項「已修／無法重現／未修」。

### 交回之後怎麼驗收

回報不算驗證。照順序做：讀 diff 並用 `git status` 確認只改了該改的；自己 grep 被改函式的所有呼叫端；只斷言
class 名稱或 mock 次數的測試不算重現；太繞的分支邏輯簡化或記下；自己重跑完整測試與 build；照專案規則做端對端驗證；
審過才合進目標分支，事後用 `acg agents remove-worktree` 刪它的 worktree。回報使用者時分開寫「它做對的」「我補的」「還沒驗的」。

### 交給 agy（Antigravity／Gemini）時

- 條款允許別的 agent 派工給**沒改過的** agy（herdr 窗格裡的互動式 agy，或 headless 的 `agy -p`）；判斷法是「拿掉外層，
  agy 自己還能把事做完」。禁止讀或轉用它的 OAuth token、改它、把它當純模型代理、多人共用額度。
- agy 寫檔**不會先問**（`--sandbox` 只限終端機指令），所以審查一定給唯讀副本，回來用 `git status` 確認副本沒被改。
- 不在 herdr 裡、或分頁塞不下時，在副本或 worktree 目錄跑 `agy -p "$(cat <交辦檔>)" --print-timeout 900s > <回報檔> 2>&1`。
- agy 也能選 Claude 模型，但額度很少；需要多一位審查者時才用。

Codex 顯示額度用完且本機有另一個帳號時，用 `acg agents switch-account <窗格>`。它依 keepalive 的用量紀錄選帳號，`/exit` 前先用 `/status` 確認 thread，等舊的 Codex 離開並比對它印出的 id，在同一窗格接回原 thread，再確認 ID。舊的 Codex 離開後任何一步失敗、窗格又回到空 shell 時，會用原帳號把同一段對話接回。沒有 `/proc` 的系統不換帳號。

## 封存拋棄式 Codex 對話

```
acg agents tidy
acg agents tidy --dry-run
acg agents tidy --yes
```

前兩個指令只預覽。若只想處理最近 N 小時沒有寫入的對話，加 `--older-than-hours N`。加 `--yes` 才會跨本機 Codex home 封存從暫存目錄或已移除的 `.worktree/<名稱>` 啟動的對話。正在使用的 thread 會略過，每個 ID 最多封存一次。需要 Codex 0.174 以上，可用原封存帳號的 `codex unarchive <id>` 還原。

引數：`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
