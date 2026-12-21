---
name: memguard
description: 查這台機器的記憶體看門狗(會停掉貼了 acg.memguard 標籤的實驗容器)是否在跑、門檻與最近一次動作
disable-model-invocation: true
allowed-tools: Bash(acg memguard status), Bash(ai-config memguard status), Bash(acg memguard check), Bash(ai-config memguard check)
---

# memguard:查記憶體看門狗

執行 `acg memguard status`,把輸出整理給使用者:有沒有啟用、是乾跑還是真的停止、門檻多少、
心跳新不新鮮(過期代表服務可能卡住或沒在跑)、監看哪些容器、最近一次動作。

要看「現在這個記憶體下會停誰」就執行 `acg memguard check`;它只列出,不會停任何容器。

規則:看門狗只停貼了 `acg.memguard` 標籤的容器,沒貼的(包含正式服務)完全不碰,也從不重啟。
容器可以再貼 `acg.memguard.min-gib=<數字>` 讓自己更早被停,但不能低於機器的門檻。
預設是乾跑,只在日誌記下會停誰;確認沒問題才用 `acg memguard enable --live` 切成真的停。
只支援 Linux 與 systemd 使用者服務;重開機後要自己起來,帳號要開 Linger
(`loginctl enable-linger`)。

啟用、停用、改門檻是改這台機器的行為,使用者明確要求才執行 `acg memguard enable|disable`,
不要自己決定。設定、心跳、日誌都只在這台,不會同步。

引數:`$ARGUMENTS`（若未代換而直接看到字面 `$ARGUMENTS`，就以使用者在指令後面接的話為引數）
