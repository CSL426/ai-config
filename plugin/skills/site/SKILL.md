---
name: site
description: 把共用記憶與知識庫做成只有自己能看的網站:查狀態、在本機預覽、上線、更新、下線
disable-model-invocation: true
allowed-tools: Bash(acg site status), Bash(ai-config site status)
---

# site:只有自己能看的筆記網站

先執行 `acg site status`,告訴使用者有沒有上線、網址、放了哪些來源、上次上傳時間、每晚更新有沒有開。

- 想先看樣子:`acg site preview`。只有這台機器打得開,指令會一直跑到按 Ctrl+C,所以放背景執行,把印出的網址給使用者。
- 加入其他 Markdown 資料夾(例如知識庫):`acg site add <路徑> [名稱]`,移除用 `acg site remove <名稱>`。路徑要是使用者說的那個。
- 上線前,使用者要先自己在 Cloudflare 控制台啟用 Zero Trust(免費版也要填付款資料),並建立一個 API token,
  權限是 Workers Scripts 編輯、Access: Apps and Policies 編輯、Access: Organizations 讀取,只給這一個帳號。
  接著請使用者在自己的終端機執行 `acg site setup <他的 email>`,在隱藏的提示貼上 token。不要請使用者把 token 貼進對話。
- 放上筆記或立即更新:`acg site publish`。它會先確認沒登入的人打不開才上傳,傳完再確認一次,不對就關站。
- 下線:`acg site down`,刪掉 Cloudflare 上的網站與登入規則,本機筆記不動。

`setup`、`publish`、`down` 會把私人筆記送到外部服務或從那裡刪除,使用者明確要求才執行。
看起來含憑證的檔案不會放上去,指令會列出來;告訴使用者是哪幾篇,不要把內容貼出來。
要分享給別人得另開一個站,這個站沒有加人的功能,也不要替使用者到 Cloudflare 手動加。

引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
