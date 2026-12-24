---
name: handoff
description: 把這條工作線的進度交接給下一個 session,或管理 context 提醒
argument-hint: '[工作線名稱] [進度與下一步] | remind [status|enable [百分比]|disable|force [百分比|off]]'
disable-model-invocation: true
allowed-tools: Bash(acg memory handoff:*), Bash(ai-config memory handoff:*)
---

# handoff:把這條工作線交接給下一個 session

使用者的流程是:交接 → 清空對話（Claude Code、Antigravity 用 `/clear`，Codex 用 `/new`）→ 接手,同一個 session 接續同一條線。交接取代壓縮:
只帶整理過的進度,不帶整段對話裡對的錯的混在一起的歷史。

## 管理 context 提醒

若引數以 `remind` 開頭,或使用者要求查看、啟用、調整、停用交接提醒,執行對應指令並回報
結果,到這裡結束,不建立交接:

```
acg memory handoff remind status
acg memory handoff remind enable [1 到 99 的百分比]
acg memory handoff remind disable
acg memory handoff remind force [百分比|off]
```

`remind` 沒指定動作時查 `status`。`enable` 預設門檻 70%,要用使用者指定的數值。

這是 Claude Code 專用的本機功能。`acg memory enable` 會一併以 70% 開啟(已設定的門檻保留),
`acg memory disable` 會移除;只想關提醒就用 `remind disable`。它讀取官方的 context 使用
百分比,保留既有的 statusLine 輸出,在送出提示或工具完成時,到門檻只提醒一次,壓縮後重設。
用到 90% 時(`force` 可改或關)就不只是提醒:沒寫好交接,這一輪不會結束;寫好後又有新進度,會再要求更新一次。
收到這個要求就照寫,不用問使用者,也不要清空或重開對話。PreCompact 只重設狀態,不要求寫交接,也不阻擋壓縮。

## 什麼時候寫交接

只有兩種情況:context 快滿或使用者要清空對話（`/clear` 或 Codex 的 `/new`）,或使用者明確要把整條線交給另一個 session
接手。只是請別的 session 幫忙做一部分(例如「叫另一台機器跑一下測試」)、或 context 還很多時,
不要寫交接,用 SendMessage（Claude Code 內建）或 `acg msg` 傳話就好;交接一寫,這條線就會出現在待接清單上,被當成整條移交。
分不清是哪一種就先問使用者。

## 做完了就不寫交接

先判斷這條線還有沒有事要做。Next 寫不出任何一項,表示這條線已經完成:接手時那則交接就已經
結案了,什麼都不用寫,告訴使用者這條線做完了。不要寫一份「沒有下一步」的交接,那只會讓它
出現在待接清單上。

## 替長期 session 取名

交接靠 session 名稱把線接回同一個 session,herdr 也用它當窗格名字。會持續好幾天的工作線
(像同事，不是一次性的小任務、測試或子 agent)要有名字。每個專案通常至少有一個這樣的 session。
acg 的提醒說這個 session 還沒有名字時，自己判斷它是不是長期的：是就取一個簡短的工作線名稱
(例如 `<專案>-main`,或照在做的事命名),執行:

```
acg memory handoff name "<名稱>"
```

在 herdr 窗格裡，這一輪結束後會自動打 `/rename`（Claude Code、Codex）並把窗格改成同名；Antigravity 沒有 `/rename`,
只改窗格名稱。不在 herdr 裡時，請使用者自己打 `/rename <名稱>`。臨時的 session 不要取名。

## 寫入交接

引數的第一個詞是工作線名稱,其餘是內容。沒給或給得不完整,你要自己補:

- **名稱**:用這個 session 實際在做的事命名,簡短好認,例如「記憶改善」「GUI 改版」。
  不要用 session id。
- **內容**:寫給不知道前因後果的人看。用下面這幾個標題分段,接手的人才不必讀完整篇才知道
  還剩什麼(`list` 會自動顯示 `## Next` 的第一項):

      ## Goal       這條線要達成什麼
      ## State      現在到哪裡:分支、版本、部署狀態
      ## Verified   實際驗證過的結論,附上怎麼驗的
      ## Refuted    試過但不成立的,寫下來才不會有人再試一次
      ## Unknowns   還不確定的,別寫成結論
      ## Next       還沒做的,一項一行

  Verified 跟 Unknowns 要分開:把推測寫得像事實,下一個人會照著做決定。沒東西可寫的段落就
  省略,不要留空標題。「繼續」這種沒有資訊的句子不算內容。

**寫之前先問清楚**:交接不是把手上的東西倒出去。Next 裡有要使用者決定的事(做哪個方案、
要不要合併、要不要動別台機器)、或 Unknowns 裡有會改變下一步怎麼做的問題，先問使用者，
等他回答再寫進交接。不要猜著寫，也不要因為後面會自動清空就跳過這一步。

決定好名稱與內容之後執行(名稱含空格要用引號):

```
acg memory handoff write "<名稱>" "<內容>"
```

這行是格式示範,要換成你決定的名稱與內容。輸出會說記在哪個專案(以這個 session 啟動的目錄為準,
不是 shell 目前所在的目錄)。

## 在 herdr 裡就自動清空接手

使用者要交接、而且是要**這個 session 清空後自己接回來**(說「交接」或打 `/acg handoff`,
沒說要交給別的 session),而這個 session（Claude Code、Codex 或 Antigravity）跑在 herdr 窗格裡(環境變數 `HERDR_PANE_ID` 有值)時，
寫完交接接著執行:

```
acg memory handoff restart "<名稱>"
```

Claude Code 若 session 已有名稱可省略線名（`acg memory handoff restart`）；Codex 與 Antigravity 必須指定工作線名稱（Antigravity 在沒有 `/proc` 的 macOS／原生 Windows 上讀不到即時 presence lock，排程時會直接拒絕並請使用者自行 `/clear`）。它會在這一輪結束後
自己送清空指令（Claude／Antigravity 用 `/clear`，Codex 用 `/new`；窗格跑的是舊版時改成結束舊程式、用新版開全新的對話；Claude 還有背景工作在跑時不換版，只清空，背景工作照跑。`claude --resume` 只換程式不清 context，不能拿來代替清空），等新對話開啟後再接手（Claude 打 `/acg:pickup`，Codex／Antigravity 送出 `acg memory handoff claim "<名稱>"` 的指示）；接手的那一輪照 pickup 的規則先跟使用者確認接手點才動工。
告訴使用者這一輪結束後會自動清空並接手；輸入框有他打到一半的字就不會動作。

使用者要「交接後換模型」「清空後改用 X」「effort 調成 high」時（只支援 Claude Code），順序是先寫交接、再清空、
再換，**不要先換模型**：換了模型就用不到原本的 prompt cache，要重讀整段長對話才寫得出交接。加在同一個指令後面：

```
acg memory handoff restart "<名稱>" --model <模型 id> --effort <low|medium|high|xhigh|max>
```

兩個都可省略其一。acg 會在空對話裡先送 `/model` 再送 `/effort`，從對話紀錄確認 Claude 接受了才接手；有一個沒生效就停在
空對話、不接手並回報，交接還在。告訴使用者：Claude 會把這兩個值記成之後新對話的預設值（`max` 除外）。
要一次對多個窗格做，見 `../agents/SKILL.md` 的「清空多個窗格並換模型」。

不要執行 restart 的情況：使用者要把這條線交給**別的** session 或別台機器(清空後這格會把線搶回來);
context 快滿是你自己判斷要交接、使用者沒開口;`write` 失敗或被拒(例如線已經被接走)。
這些情況寫完交接告訴使用者，由他決定什麼時候清空；在 herdr 窗格裡若他之後忘了先清空就直接認領，`claim` 偵測到是這段對話寫的線時也會自動排好清空再接手。

不在 herdr 裡，或 restart 失敗時，把結果回報給使用者，告訴他可以清空對話（Claude Code、Antigravity 用 `/clear`，Codex 用 `/new`）,
之後打 `/acg:pickup`（支援外掛斜線指令的工具）、`/acg pickup` 或說「接著做」就能接回來。

## 自己替別的窗格清空或重開時

能用 `acg memory handoff restart`、`acg agents restart` 就用它們,下面這些陷阱它們都處理掉了。非得自己動手
(例如替小弟窗格清空)時:

- 送 `/clear` 前先確認交接檔存在(`acg memory handoff list` 看得到那條線);沒有交接就清空,這條線就丟了。
- `claude --resume` 不等於清空:它重開行程、接回同一段對話,只能拿來套用新版,context 一點都沒少。
- 從 Windows 的 Git Bash 送斜線指令要加 `MSYS_NO_PATHCONV=1`,不然 `/clear` 會被改寫成 Windows 路徑。
- `herdr agent prompt` 的 `--timeout` 要配 `--wait`,單獨用會被拒絕。

它說「這條線已經被 X 接走了」,表示別的 session 已經在做這條線,你手上的是舊進度。不要加
`--force` 蓋過去(那會把線變回待接手、清掉接手紀錄);換一個名稱寫成新的一條,或先跟
使用者確認。

引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
