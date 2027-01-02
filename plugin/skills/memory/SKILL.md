---
name: memory
description: 看共用記憶的狀態、索引漂移與疑似憑證的筆記
disable-model-invocation: true
allowed-tools: Bash(acg memory status), Bash(ai-config memory status), Bash(acg memory autopush status), Bash(ai-config memory autopush status), Read(~/.claude/shared-memory/**)
---

# memory:看共用記憶的狀態

執行 `acg memory status`,把結果整理給使用者。重點看這幾件事:

- **共用連結與各工具入口**是否都已安裝。沒裝的話開新會話讀不到記憶。
  agy 需要正確的 `~/.gemini/config/rules/acg-global.md`，且 `~/.claude/CLAUDE.md`
  要有記憶區塊。停用記憶後仍保留全域規則入口。
- **Codex 與 Antigravity 有沒有裝 Remember**。安裝後才會把工作記入專案日誌。Codex 透過本機
  marketplace 安裝固定 Git commit 的快照，快照只包含 Git 追蹤的檔案。首次安裝或從 Git checkout
  遷移後，acg 若列出還沒核准的 hook，用 Codex 的 `/hooks` 審查。缺少的工具可由使用者執行
  `acg memory enable codex` 或 `acg memory enable agy` 安裝。
- **索引漂移**。有筆記沒被索引連到,下次開會話就讀不到它;索引連到不存在的檔案,表示
  連結該清掉。索引的摘要是人寫的,無法自動重建,只能回報,由人決定怎麼補。
- **疑似含有憑證的筆記**。掃的是會同步的檔案(含專案日誌與交接)。還沒上傳的會被留在本機,
  其他筆記照常同步;session 開頭也會提醒。先自己讀那幾份,找出觸發的那一行。值是佔位詞
  (`unused`、`dummy`、`example`、`placeholder`、`redacted` 已經不會被抓)但沒被
  認出來時,把值改寫成 `<unused>` 這種尖括號寫法再推,意思不變、不需要放行。其他誤判
  (講規則的字面、說明文字)就跟使用者說是哪一行、為什麼不是金鑰,請使用者執行
  `acg memory push --allow-secret-path <那份的路徑> --yes`(路徑照提醒寫的 `memory/...`,
  或 `~/.claude/shared-memory/...` 的絕對路徑都可以;資料庫落後遠端時會先自己快轉):放行要使用者自己同意,auto mode 也會
  擋下 agent 自己放行。只放行讀過的那幾份,不要用 `--allow-secrets`:它對整次推送都不檢查,別份裡的真金鑰會一起上去。
  放行過的那幾行(以推出去的那一版為準)會記住(只存雜湊，在 `memory/.secret-reviewed`,推完才寫、下次記憶推送帶到別台),之後一字不差出現在別份筆記就不會再擋;同一個 key 換了值就是另一行，照樣擋。筆記裡用行內程式碼寫的 shell 預設值(`` `NAME:-admin` `` 這類公開預設或佔位詞)不算憑證。
  像真金鑰(`ghp_`、`sk-` 開頭、`key=` 後面一串英數),或你讀不到內容時,才交給使用者:
  真的是金鑰就刪掉那個值並換一組新的。本機日誌不同步,不在掃描範圍。
- **還沒同步的專案數**,status 分兩行講:
  - 「另外 N 個專案的日誌還沒同步」:現在的 session 正在寫的日誌。有開每晚自動上傳的機器,
    排程會在上傳前自動 adopt 有 git 遠端的專案;沒有遠端的只列在排程日誌裡,要手動 adopt
    (鍵值只是目錄名稱,兩台機器上不相干的同名目錄會混在一起)。告訴使用者今晚會處理,
    或現在用 `acg memory adopt all`。家目錄以外(例如 Windows 的 G:、D:)的專案也算在內,
    是從 Claude 的對話紀錄找到的;放在 Google Drive 這類不能建連結的磁碟上時,日誌照樣同步,
    只是專案裡不會有 `.remember` 連結,這是正常的。
  - 「另有 M 個專案只剩舊時代的 .remember」:acg 接管日誌之前留在專案裡的資料夾,之後不會
    再變,所以排程不碰。要同步就手動 `acg memory adopt <路徑>`,不要就刪掉,讓使用者決定。
  兩種都不要代跑:adopt 會搬動專案裡的檔案。

- **衝突副本**(檔名像 `<名稱>.conflict-<主機>-<日期>.md`)。兩台都改了同一則筆記時,pull、
  memory push 與每晚的排程會自動合併,兩邊的行都保留;只有合併不了的(遠端刪掉或搬走了、
  不是 markdown、二進位檔)才會原位放遠端版本,這台的版本另存成副本並一起上傳,session 開頭
  會列出來。副本裡是某台當時的內容,不是垃圾:讀過、跟使用者確認要併回哪裡,併好再刪掉副本,
  然後 `acg memory push`。不要自己整份丟掉任何一邊。

若有未保存的記憶變更,提醒可以用 `acg memory push` 保存。由你代跑時要加 `--yes`:它推之前
會問「Commit and push these changes? [y/N]」,agent 的 shell 沒有終端機可以回答,不加就只會
印出「沒有終端機可以回答這個確認;要接受請加 --yes 重新執行」並取消。

引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
