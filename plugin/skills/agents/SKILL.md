---
name: agents
description: 列出本機 herdr 窗格裡的 Claude、Codex、Antigravity agent 版本與狀態，或在工具更新後安全重開舊版窗格
argument-hint: '[list | restart <窗格> | restart --stale [--dry-run]]'
disable-model-invocation: true
allowed-tools: Bash(acg agents list), Bash(ai-config agents list), Bash(acg agents restart:*), Bash(ai-config agents restart:*)
---

# agents：查看與重開本機 herdr 窗格裡的 agent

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
- 原地送 `/exit` 等 shell 回到提示，再用各家的 resume 指令在同一窗格接回原本的對話（Claude 若原本有 `bridgeSessionId` 會加 `--rc`；Codex 會保留原行程的 `CODEX_HOME` 與 `CODEX_SQLITE_HOME` 並以 `command codex` 繞過 shell 函式；Antigravity 用 `agy --conversation=<id>`）。
- 重開後驗證 session id 相同（Claude 有 `--rc` 時同時驗證 `bridgeSessionId` 與畫面上的 `remote-control is active`）且回到 `idle`；失敗自動重試一次，再失敗會寫進 hook log、送 herdr 通知並記下 SessionStart 提醒，且若窗格變成空 shell 會再打一次 resume，絕不留空 shell。
- 如果目標包含目前正在跑這則指令的窗格（`HERDR_PANE_ID`），會改排到背景程序等這一輪結束後再重開，避免 `/exit` 把進行中的 `acg` 殺掉。
- 若要在每晚自動更新後自動重開舊版窗格，使用者可開啟 `acg autoupdate restart-sessions enable`（預設關閉）。

引數：`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
