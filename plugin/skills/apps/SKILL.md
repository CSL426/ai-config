---
name: apps
description: 讓跑不了 acg 的 app(Muse)也用同一套規則、技能和共用記憶:寫導覽到 memory/APPS.md、印出要貼進 app 的指示。使用者說「讓 Muse 也有我們的記憶」「手機上的 app 也要套用」時使用。
disable-model-invocation: true
allowed-tools: Bash(acg apps status), Bash(ai-config apps status), Bash(acg apps setup muse), Bash(ai-config apps setup muse), Bash(acg apps instructions muse), Bash(ai-config apps instructions muse)
---

# apps:給跑不了 acg 的 app 同一套記憶

Muse 這類 app 在雲端或手機上,裝不了 acg,acg 也推不進去。做法是讓 app 自己用它的
GitHub 授權讀資料庫,acg 只負責寫一份導覽給它:

1. 執行 `acg apps setup muse`:把導覽寫到 `memory/APPS.md`(讀什麼、不讀什麼、技能怎麼用),
   並印出一句要貼進 app 的指示。
2. 導覽要推上去 app 才讀得到:執行 `acg memory push`,或等每晚的自動上傳。
3. 請使用者在 app 的 GitHub 授權裡選資料庫那個 repo,再把指示貼進 app 的自訂指示或記憶。
   授權和貼上都只能由使用者自己做。

全部技能都開放給 app;需要在電腦上執行的步驟它做不到時,導覽要它照實說哪一步做不到。
`acg apps status` 只看導覽寫了沒,看不到 app 那邊有沒有設好。

引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數；沒給 app 名稱就當成 `muse`）
