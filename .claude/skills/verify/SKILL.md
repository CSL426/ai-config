---
name: verify
description: ai-config（acg）改完東西之後怎麼自己驗、看到什麼才算過。改了 ai_config、hook、launcher、安裝腳本、plugin 或 gui 後，在說「好了」、commit 或開 PR 之前使用；使用者說「驗證」「測一下」「確認有沒有好」時也用。
---

# 驗證 acg 的改動

原則：沒親眼看到它動，就不說修好了。測試過只代表測試過；沒測到的平台和情況要明講。

## 1. 先看到它壞

- 修 bug：先重現，再改。新測試要拿到舊程式碼上跑一次，**看到它失敗**才算數。
- 加檢查或擋東西的規則：餵它一個該擋的，看到真的擋下。
- 測試不要把出問題的那一段換掉。PowerShell 函式呼叫了不存在的 `acg.exe`，就是因為測試剛好替換了那個路徑。

## 2. 本機檢查

```
scripts/check.sh                          # 全部：ruff、pyright、每份測試，平行跑
scripts/check.sh tests/test_messaging.py  # 改到一半，只跑相關的
```

過的樣子：最後一行是 `✓ all checks passed`，結束碼 0。它會列出沒跑的那一份，回報時照講。
改到 `hook/` 或 `launcher/` 再加：

```
cargo test --manifest-path hook/Cargo.toml && cargo build --release --manifest-path hook/Cargo.toml
cargo test --manifest-path launcher/Cargo.toml
```

`hook/` 沒編譯時，跟 Python 的比對測試會整份略過，看起來像過了。
改到 `gui/`：在 `gui/` 用 `pnpm` 跑它的型別檢查和 Playwright 測試（指令看 `gui/package.json`）。

## 3. 用真的東西跑一次

照改到的地方選，不用每種都做：

| 改到 | 怎麼驗 | 過的樣子 |
|---|---|---|
| CLI 指令 | `python -m ai_config <指令>`，先 `--dry-run` 或用暫存的 `HOME`、`AI_CONFIG_CONFIG` | 輸出和結束碼都對，真的設定沒被動到 |
| 讀寫 herdr 窗格 | 開一個測試分頁（`herdr tab create --no-focus`），閒置、忙碌、有草稿各試一次 | 訊息只送一次；有草稿時不打字 |
| Claude hook | 暫存的 settings 檔加 `claude --settings <檔>`，用最便宜的模型開在測試分頁 | 該出現的出現，該擋的擋下，其他安靜 |
| 安裝、更新、版本切換 | CI 打包後跑 `scripts/e2e-install.sh`／`.ps1`；含退回上一版 | 全部 PASS |
| 用到 agy、Codex 等外部工具 | 用這台裝的真版本跑一次，不只靠假的 | 記下版本號 |

測試分頁、測試交接、暫存資料夾是自己開的，驗完就清掉。不要拿使用者正在用的窗格來測。

## 4. 每個出口都跟上

對照 `AGENTS.md` 的 Surfaces：CLI、`--help`、`guide.py`、桌面版、plugin 的 skill 與版號、補全。不用改的也說一聲。

## 5. CI 與發版

- 三個平台都要看。macOS 顯示失敗先查是不是 GitHub 沒給機器（訊息是 `was not acquired by Runner`）；是才重跑，不是就當真的失敗。
- 合併前用 `gh pr checks <PR>` 親眼確認，不要只信等待腳本說的「全綠」。
- 偶爾失敗的測試也有原因，先找出來再決定要不要重跑。
- 發版後在這台 `acg update <版本>`，用**裝好的那一版**再跑一次第 3 步。只在原始碼跑過不算。

## 回報

說清楚三件事：驗了什麼、看到什麼結果、什麼沒驗到（平台、情況）。Windows 只有 CI 跑過、沒有實機時照實寫。
