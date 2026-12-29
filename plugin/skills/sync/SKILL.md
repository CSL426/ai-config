---
name: sync
description: 把資料庫的更新拉下來,然後顯示差異
argument-hint: '[claude|codex|agy|all]'
disable-model-invocation: true
---

# sync:把資料庫的更新拉下來

執行 `acg pull [claude|codex|agy|all]`。

拉取只快轉。共用記憶(`memory/`)的筆記例外:本機未保存的筆記遠端也改過時,pull 會自動
合併,兩邊的行都保留(兩台把同一行改成不同內容時兩行都會在,不會遺失),結果仍是未保存的
修改,之後照常 `acg memory push`。輸出會列出「已自動合併」的筆記。

合併不了的筆記(遠端刪掉或搬走了、不是 markdown、二進位檔)不會擋下 pull:原位放遠端的
版本,這台的版本另存成旁邊的 `<名稱>.conflict-<主機>-<日期>.md` 衝突副本,下次推送會一起
上傳,session 開頭也會提醒。告訴使用者是哪幾份,請他把副本裡要的內容併回原檔後刪掉副本;
不要自己決定丟掉哪一邊。

若 pull 拒絕執行,原因通常是遠端改了本機也有未保存修改的工具設定(claude/、codex/、agy/)、
分支分岔、或有進行中的 git 操作。把真正的原因告訴使用者,並指出對應的做法:

- 本機未保存的修改如果跟遠端一模一樣(例如兩台都歸檔了同一份交接,換行不同也算),pull 會
  自動改用遠端那份,不會擋下來。
- 工具設定真的改得不一樣時,**不要叫使用者先 `/acg save`**:落後遠端時 push 一定被拒絕,那是死路。
  要在資料庫 commit 本機修改後 `git pull --rebase` 解衝突,或放棄本機修改再 pull。
- 分岔就要人工處理。

拉完之後它會顯示狀態。設定與技能還沒套用到各工具家目錄,要套用得另外執行
`acg apply`,那會覆寫本機檔案,所以先問過使用者再做。共用記憶是例外,它拉下來就生效。
這台有自己裝的外掛、hook、技能或代理時,用 `acg apply --soft`:加入和更新共用的,這台獨有的留著。
`acg apply mode soft` 設成這台的預設;不設就是 `hard`,完全照共用版,多的會刪掉或停用。

`acg apply` 印出清單和 `--accept <代碼>` 時,代表這次會裝上能執行的東西或放寬權限,而且還沒寫入任何檔案。
把清單給使用者看,他同意了才加上代碼重跑。

拉取後若只要檢查或套用 Herdr，用 `acg status --category herdr` 或
`acg apply --category herdr`。全部範圍也包含已安裝的 Herdr（含補齊缺漏或過舊的 `claude`、`codex` 各 `CODEX_HOME`、`antigravity-cli` integration 並自動信任 Codex hook）。

引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
