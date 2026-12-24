---
name: pickup
description: 接手一條交接出來的工作線,並讀取它的進度
argument-hint: '[專案路徑] [工作線名稱]'
disable-model-invocation: true
allowed-tools: Bash(acg memory handoff:*), Bash(ai-config memory handoff:*)
---

# pickup:接手一條交接出來的工作線

引數的第一個詞若是一個存在的目錄,就是要看那個專案的交接線,列表時把它傳給 `list`;
其餘的詞才是工作線名稱。沒給路徑就看目前這個專案。

沒指定名稱時,先試著認領這個 session 自己留下的線:

```
acg memory handoff claim
```

不帶名稱時,它接走的是交接時記下的 session 名稱跟現在一樣的**每一條**線,先找這個專案,找不到再找
其他專案(session 中途進到別的 repo 寫的交接會記在那邊),接到別專案的線時會說記在哪。使用者的流程是
handoff → 清空對話（Claude Code、Antigravity 用 `/clear`，Codex 用 `/new`）→ pickup,名字不會變,所以這一步通常就接到了,不用再問。一次收工寫了好幾條
(例如兩個主題各寫一條)也一起接走,輸出用 `════ <線名> ════` 分段;每一條都要讀,確認接手點時逐條說。

它說讀不到名稱,或沒有這個名稱留下的線時,才列出有哪些可接(有路徑就接在後面):

```
acg memory handoff list [專案路徑]
```

列表只含這個專案的工作線;最後若說「這個 session 在專案 X 留了一條線」,那條才是使用者要接的,
用 `acg memory handoff claim "<那條線>"` 認領,不要改接這個專案裡別的線。其餘照數量決定:

- **沒有**:告訴使用者目前沒有可接的線,到這裡結束。
- **只有一條**:直接認領,不用再問,因為沒有第二個選項。認領前先把名稱與摘要說一遍,
  讓使用者知道接的是哪條。但它標著 `⚠ 可能已過期` 時要先問:那多半是別的 session
  很久以前留下的線,不是使用者現在想接的。
- **兩條以上**:問使用者要接哪一條,不要自己挑。

指定了名稱,或只有一條可接,就認領它(名稱含空格要用引號):

```
acg memory handoff claim "<工作線名稱>"
```

這行是格式示範,要換成實際的名稱。

標著 `⚠ 可能已過期` 的線,裡面的進度可能已經被別處的工作蓋過去:先對照現況,不要照著它的
待辦直接做。

如果 `claim` 發現要接的線就是**目前這段對話自己寫的**(使用者還沒清空對話就跑了 pickup):

- 在 herdr 窗格裡（Claude Code、Codex、Antigravity 皆適用）:`claim` 不會認領那條線,而是直接排好背景程序、印出「這一輪結束後會自動清空再接手」（Claude／Antigravity 送 `/clear`，Codex 送 `/new`）。窗格跑的是舊版程式時(Linux 判斷得出來),不只清空,會結束舊程式、用新版開全新的對話(原本開著 Remote Control 就帶 `--rc`),取回名字後再接手;新版起不來就接回原本的對話並回報;Claude 還有背景工作在跑(例如等 CI 的指令)時不結束舊程式,只清空再接手,背景工作照跑,並用 herdr 通知這次沒換版。照 `claim` 的輸出轉告使用者(輸入框有草稿時不會動作)就結束這一輪,**不要自己叫使用者手動清空**,也不要再重試 `claim`。
- 不在 herdr 裡:`claim` 會照舊認領並印一句提醒請使用者先清空對話,把這句提醒轉告使用者。

認領會印出那條線的進度,同時把這則交接結案、記下是誰接走的。寫交接的那個舊 Claude Code session
(`/clear` 之前那個)的對話紀錄會被移到 `~/.claude/archived-sessions/`,`/resume` 就不會
再列出一堆同名的對話;輸出裡提到這件事時照實轉告,要找回就把檔案搬回 `~/.claude/projects/`。讀完之後,用你自己的話跟使用者
確認理解的接手點,再開始工作。收工時若還沒做完,用 `/acg:handoff`（支援外掛斜線指令的工具）、`/acg handoff` 或說「交接」寫一份新的交接。

## 自己替別的窗格清空或重開時

能用 `acg memory handoff restart`、`acg agents restart` 就用它們,下面這些陷阱它們都處理掉了。非得自己動手
(例如替小弟窗格清空)時:

- 送 `/clear` 前先確認交接檔存在(`acg memory handoff list` 看得到那條線);沒有交接就清空,這條線就丟了。
- `claude --resume` 不等於清空:它重開行程、接回同一段對話,只能拿來套用新版,context 一點都沒少。
- 從 Windows 的 Git Bash 送斜線指令要加 `MSYS_NO_PATHCONV=1`,不然 `/clear` 會被改寫成 Windows 路徑。
- `herdr agent prompt` 的 `--timeout` 要配 `--wait`,單獨用會被拒絕。

被拒絕表示這條線已經被別的 session 接走了。把是誰告訴使用者,不要自己重試。

引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
