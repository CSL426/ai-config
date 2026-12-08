---
name: agents
description: 管理本機 Herdr 的 Claude、Codex、Antigravity 窗格，招募幫手、派工或切換 Codex 帳號。
argument-hint: '[spawn|send|close|switch-account]'
disable-model-invocation: true
---

# agents

## 招小弟

有一塊可以獨立交付的實作時找 Codex。需要審查或第二意見時找 Antigravity。Claude 子代理適合唯讀研究。

1. 寫一份能獨立閱讀的交辦檔，列出目標、背景、檔案範圍、驗收方式、是否允許提交，以及回報格式。需要改程式時，給每個幫手一個放在專案 `.worktree/` 下的獨立 worktree。
2. 在老大的 herdr 窗格內執行 `acg agents spawn codex --name "<任務名稱>" --cwd .worktree/<名稱> --brief <交辦檔>`。簡短任務也可以用 `--prompt <文字>`。同分頁有閒置且沒有待接交接的幫手時，先確認現有工作目錄及對話適不適合沿用。每頁維持約 4～6 格，CLI 在已有 5 格時會在同 workspace 開新分頁。
   任務標籤最多 12 字。省略 `--name` 時，`--brief` 取交辦檔檔名。啟動失敗會關閉剛建立的窗格。
3. 沿用的幫手若已獲使用者授權接收老大派工，用 `acg msg send <幫手窗格> "<任務>"`。需要直接在空白輸入框送出文字時用 `acg agents send <幫手窗格> "<文字>"`，它會連同任務更新 acg 建立的窗格標籤。遇到 Codex 的 Hooks need review，請使用者審查。
4. 幫手完成後用 `acg msg send <老大窗格> "<結果、驗證與未確認事項>"` 回報。老大讀 diff、重跑驗證、確認發現後才收下結果。
5. 用 `acg agents close <幫手窗格>` 關閉這個流程建立的窗格。移除 worktree 前，確認所有 herdr 窗格的工作目錄都已離開它。

Codex 顯示額度用完且本機有另一個帳號時，用 `acg agents switch-account <窗格>`。它依 keepalive 的用量紀錄選帳號，等舊的 Codex 離開，在同一窗格接回原 thread，再確認 ID。

引數 `$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
