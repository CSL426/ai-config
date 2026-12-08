---
name: share
description: 把一個 Claude 技能分享給 Codex 與 Antigravity
argument-hint: '<技能名稱> [--to both|codex|agy]'
disable-model-invocation: true
allowed-tools: Bash(acg share:*), Bash(ai-config share:*), Bash(acg unshare:*), Bash(ai-config unshare:*)
---

# share:把 Claude 技能分享給 Codex 與 Antigravity

執行 `acg share <技能名稱> [--to both|codex|agy]`。

來源可以是 `~/.claude/skills/` 底下的技能,或已安裝外掛帶的技能。找不到會直接報錯,
不要自己猜名稱。

`~/.claude/skills/` 底下、由資料庫管理的技能,apply 時本來就會投影給 Codex 與
Antigravity,不需要分享。分享是給「只想給 Codex 或 Antigravity」或「外掛帶的技能」用的。

預設分享給兩邊,用 `--to codex` 或 `--to agy` 可以只給一邊。分享只是把來源複製進資料庫的
共用區;要讓其他工具真的讀到,還要對收到的工具執行 `acg apply codex --category skills` 或
`acg apply agy --category skills`,那會寫入它們的家目錄,先問過使用者。不要省略工具名:
那會連 Claude 一起套用,而 Claude 的技能目錄是完整鏡像,還沒推進資料庫的技能會被刪掉。

`~/.claude/skills/` 的技能分享到 `both` 之後，每次 `acg push claude` 都會從原檔重新複製那份共用副本，
不用再手動重跑 share;`acg status` 看到「shared copy behind」就是還沒推。`--to codex`、`--to agy`
的副本當作那個工具專用的改寫版，收集時不會被蓋掉。

取消分享用 `acg unshare <名稱>`,它只移除共用副本,`~/.claude/skills/` 底下的原檔會留著。

引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
