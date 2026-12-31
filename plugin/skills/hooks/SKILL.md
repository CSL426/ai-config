---
name: hooks
description: 列出這台的 Claude Code hook,或把一個 Claude Code hook 分享給 Codex 與 Antigravity(共用 hook)
argument-hint: '[list | share [<編號> --name <名稱> [--to both|codex|agy]] | unshare <名稱> | sync [--dry-run]]'
disable-model-invocation: true
---

# hooks:本機 hook 與共用 hook

沒有引數就執行 `acg hooks list`,分兩段回報:

- **本機 hook**(commit-style、command-guard、memory-entry、handoff-reminder):指向這台的
  執行檔,不同步。開關用 `acg hooks enable|disable <名稱>`。command-guard 的規則在資料庫
  `claude/command-guard.json`(`rules` 管 Bash 指令,`agent_rules` 管子代理要指定的
  model,或用 `subagent_type`+`when_env` 在某個環境裡整個擋掉一種子代理,例如 herdr 裡的 `codex:`),跟著同步;hook 本身每台各自開。
- **共用 hook**:在 Claude Code 寫一次,`apply` 時也寫進 Codex(每個 CODEX_HOME 的
  `hooks.json`)與 Antigravity(`~/.gemini/config/hooks.json` 的 `acg-<名稱>`)。列表會說
  哪個工具收不到、為什麼。
- 記憶開著(有 memory-entry)時,`apply` 另外替 Codex 與 Antigravity 裝 acg 自己的開場提醒
  (`acg-notices-codex`、`acg-notices-agy`,定義不能取這兩個名字):Claude 開場聽到的
  夜間失敗提醒與「這格跑的是舊版」,它們也聽得到。窗格改名同步與 context 提醒仍只在 Claude。
  `hooks list` 與桌面 App 會把它們列在定義後面、標成內建,一樣顯示各工具與 Codex 信任狀態;
  它們不能 `unshare`,要關就關記憶(memory-entry)。
- 有兩個以上 Codex 帳號又有 `/proc` 的機器，`apply` 另外替 Codex 裝 `acg-quota-codex`
  (`PostModelRequest`):額度用完時自動換帳號接回同一段對話並打「繼續」,見 agents 技能。
  一樣標成內建、不能取這個名字當定義。
- 找得到 herdr 時，`apply` 才裝內建的 `acg-sidebar-codex-start`、`acg-sidebar-codex-model`
  和 `acg-sidebar-agy-start`、`acg-sidebar-agy-prompt`。兩者在 `SessionStart` 更新側欄，
  Codex 0.177 以上另在 `PostModelRequest` 更新，須有對話 ID 且只有一個符合的窗格，
  只採計 context 狀態列的用量。agy 的 `UserPromptSubmit` 轉成 `PreInvocation`，後續步驟也會更新。
  同一窗格成功回報後暫停 15 秒，畫面空白或查詢失敗可在下一事件重試。
  context 剩餘低於 30% 黃、低於 15% 紅，Codex 五小時或週用量
  超過 70% 黃、超過 90% 紅，取最嚴重的顏色，其餘為綠。這些名稱保留，不能 `unshare`。

## 只同步共用 hook

資料庫裡的共用 hook 改了(例如指令換了路徑),Codex 與 Antigravity 要等下一次 `acg apply` 才會收到,
而 `apply` 連設定、規則、技能一起套,Codex 的 `config.toml` 若有只在這台的設定會被蓋掉。只想讓兩邊的
hook 跟上時用 `acg hooks sync`:它只改寫每個 CODEX_HOME 的 `hooks.json` 與 Antigravity 的 hook 檔,
並記下 Codex 的信任;`--dry-run` 先列出會動哪些檔。會改檔,所以先問使用者,不要自己跑。
新增或改過的 hook 它會先列出來、印出 `--accept <代碼>`;使用者看過同意了才加上代碼重跑。

## 分享

1. `acg hooks share` 列出 Claude Code 自己寫的 command hook,每個有編號。
2. 跟使用者確認要分享哪個、取什麼名字(小寫英數與 `. _ -`),再執行
   `acg hooks share <編號> --name <名稱>`;只給其中一個工具時加 `--to codex` 或 `--to agy`。
3. 執行 `acg apply` 寫進各工具,`acg push` 同步到其他機器。

寫 hook 時以 Claude Code 為準:Codex 吃同一種格式。Antigravity 由 acg 轉接,但它**不給
指令的輸出**,需要知道結果的 hook 要能改用 `cwd` 判斷;它只接 `Bash` 的 matcher 與
PostToolUse、SessionStart、UserPromptSubmit。Antigravity 的 UserPromptSubmit 走 `PreInvocation`,
一則訊息只跑一次,結果在每個模型步驟前注入。Codex 沒有 `Stop`。
其他事件留下的內容由 `acg-inject`(PreInvocation,每步都跑)交給模型;Linux 與 macOS 上
它先用 shell 檢查有沒有待交的內容,沒有就不啟動 acg,Windows 上仍每步啟動 acg。

## Codex 的信任紀錄

acg 部署後會逐一驗證各 CODEX_HOME 的共用 hook 與 Herdr 整合 hook，並用 Codex 回報的
hash 記錄信任。自動信任無法完成時，請到對應的 Codex 輸入 `/hooks` 審查。`acg hooks list`
會列出沒有共用 hook 信任紀錄的 home，並直接問每個 Codex 帳號還有哪些 hook 待審（外掛的列外掛名稱，
外掛更新後常要重審）。其他 hook 由使用者在 Codex 審查，不要代按。

Windows 上 Codex 拿到的是 `acg __agy-hook --run <名稱> <hash>`,由 acg 用 Git Bash 跑。
定義變更時，acg 部署後會重新驗證並記錄信任。hook 沒反應時看
`~/.local/state/acg/hook-errors.log`:失敗、逾時,或「snapshot changed since this
tool was applied」(只 apply 了另一個工具)都記在那裡,後者重新 apply 那個工具就好。

## 取消分享

`acg hooks unshare <名稱>` 把它放回 Claude Code 自己的 settings.json,再 `acg apply`
從另外兩個工具移除。

引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
