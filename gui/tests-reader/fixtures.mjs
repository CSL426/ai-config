import crypto from "node:crypto";

function makeId(source, relPath) {
  return crypto
    .createHash("sha256")
    .update(`${source}/${relPath}`)
    .digest("hex")
    .slice(0, 16);
}

function makePage({ source, path, kind, group, title, name, summary, updated, body, plain }) {
  const buf = Buffer.from(body, "utf8");
  return {
    meta: {
      id: makeId(source, path),
      source,
      path,
      kind,
      group,
      title,
      name,
      summary,
      updated,
      bytes: buf.byteLength,
    },
    body,
    plain:
      plain ??
      body
        .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1")
        .replace(/[#*`]/g, ""),
  };
}

const rawPages = [
  makePage({
    source: "memory",
    path: "projects/alpha--service/architecture.md",
    kind: "note",
    group: "alpha/service",
    title: "架構與同步設計",
    name: "架構與同步設計",
    summary: "整理離線快取與跨裝置同步的核心邊界，避免重複寫入。",
    updated: "2026-12-24",
    body: `# 架構與同步設計

這份筆記說明專案的架構分層與資料同步原則，確保桌機與手機閱讀一致。

## 連結與導覽

- 相對路徑（中文）：[子筆記](./sub/子筆記.md)
- 相對路徑（編碼）：[編碼子筆記](./sub/%E5%AD%90%E7%AD%86%E8%A8%98.md)
- 回到上層參考：[全域指南](../../root-guide.md)
- 指定標題段落：[目標頁第二小節](target.md#%E5%B0%8F%E7%AF%80%E4%BA%8C)
- 遺失相對連結：[不存在的說明](./missing.md)
- 同名維基連結：[[同名文件]]
- 自訂顯示名稱：[[目標頁|前往目標顯示名]]
- 遺失維基連結：[[不存在的頁]]
- 外部參考：[範例文件](https://example.com/guide)

## 同步流程摘要

同步時先比對雜湊值，只有異動檔案才重新上傳。遇到網路中斷會保留本機快照，不會覆蓋既有內容。

\`\`\`ts
export const syncEndpoint = "https://example.com/api/v1/notes/sync/manifest?mode=incremental&verify=strict&checksum=sha256-0123456789abcdef0123456789abcdef";
\`\`\`

## 狀態對照表

| 階段 | 輸入 | 檢查項目 | 預期結果 | 錯誤處理 | 備註 |
| --- | --- | --- | --- | --- | --- |
| 掃描 | 本機資料夾 | 副檔名與隱藏檔 | 列出合法頁面 | 跳過並記錄 | 不動原始檔 |
| 消毒 | 原始文字 | 憑證樣式偵測 | 疑似項目略過 | 計入 withhold | 頁尾提示筆數 |
| 打包 | 合法頁面 | 雜湊與排序 | 輸出可重現套件 | 失敗則中止 | 保留舊版 |
`,
  }),
  makePage({
    source: "memory",
    path: "projects/alpha--service/sub/子筆記.md",
    kind: "note",
    group: "alpha/service",
    title: "子筆記內容",
    name: "子筆記",
    summary: "放在子資料夾的中文檔名筆記，用來驗證相對與上層路徑。",
    updated: "2026-12-23",
    body: `# 子筆記內容

這是一篇位於子資料夾的中文檔名筆記。

返回上層主頁：[架構與同步設計](../architecture.md)
`,
  }),
  makePage({
    source: "memory",
    path: "projects/alpha--service/same-name.md",
    kind: "note",
    group: "alpha/service",
    title: "同名文件（alpha/service）",
    name: "同名文件",
    summary: "屬於 alpha/service 群組的同名測試頁。",
    updated: "2026-12-22",
    body: `# 同名文件（alpha/service）

這是 alpha/service 群組內的同名文件，維基連結應優先連到此處。
`,
  }),
  makePage({
    source: "memory",
    path: "projects/alpha--service/target.md",
    kind: "note",
    group: "alpha/service",
    title: "目標頁",
    name: "目標頁",
    summary: "用於驗證指定標題錨點與自訂顯示名稱連結。",
    updated: "2026-12-21",
    body: `# 目標頁

## 小節一

第一段的示範內容，包含搜尋關鍵字「架構」但沒有另一個詞。

## 小節二

這裡是第二小節的錨點目標位置，跳轉後應捲動到此標題。
`,
  }),
  makePage({
    source: "memory",
    path: "root-guide.md",
    kind: "note",
    group: "全域",
    title: "全域指南",
    name: "全域指南",
    summary: "跨專案共用的閱讀與寫作原則。",
    updated: "2026-12-20",
    body: `# 全域指南

所有筆記以繁體中文為主，維持短段落與清楚標題，方便搜尋與回顧。

在離線閱讀與同步檢查之前，先確認檔案編碼為 UTF-8。
`,
  }),
  makePage({
    source: "memory",
    path: "handoff/2026-12-25-deploy.md",
    kind: "handoff",
    group: "交接",
    title: "交接：閱讀器部署確認",
    name: "2026-12-25-deploy",
    summary: "交接與待辦事項，預設不混入一般筆記。",
    updated: "2026-12-25",
    body: `# 交接：閱讀器部署確認

本則交接包含唯一搜尋關鍵字：交接專屬暗號。

請在下一個工作段確認安全標頭與快取設定。
`,
  }),
  makePage({
    source: "memory",
    path: "journal/2026-12/12-24.md",
    kind: "journal",
    group: "2026-12",
    title: "工作日誌 2026-12-24",
    name: "12-24",
    summary: "整理當日調整與驗證記錄。",
    updated: "2026-12-24",
    body: `# 工作日誌 2026-12-24

完成了目錄結構整理，並確認交接專屬暗號不會出現在預設筆記搜尋中。
`,
  }),
  makePage({
    source: "kb",
    path: "架構/same-name.md",
    kind: "note",
    group: "架構",
    title: "同名文件（知識庫架構）",
    name: "同名文件",
    summary: "屬於知識庫「架構」群組的另一篇同名文件。",
    updated: "2026-12-19",
    body: `# 同名文件（知識庫架構）

這是另一群組的同名文件，不應在 alpha/service 的頁面中被誤選。
`,
  }),
  makePage({
    source: "kb",
    path: "前端/xss-sample.md",
    kind: "note",
    group: "前端",
    title: "消毒安全測試樣本",
    name: "消毒安全測試樣本",
    summary: "包含各種不安全 HTML、javascript 連結與外部圖片。",
    updated: "2026-12-18",
    body: `# 消毒安全測試樣本

以下惡意標籤皆不得執行：

<script>window.__xss = 1</script>

<img src="x" onerror="window.__xss = 2">

<svg onload="window.__xss = 3"></svg>

<a href="javascript:window.__xss = 4">惡意原生連結</a>

[惡意馬克連結](javascript:window.__xss = 5)

<div style="color:red" onclick="window.__xss = 6">惡意行內樣式</div>

![外部圖片](https://example.invalid/remote.png)

<img src="https://example.invalid/raw.png" alt="原始遠端圖">

[官方文件](https://example.com/docs)
`,
  }),
];

rawPages.sort((a, b) =>
  a.meta.source.localeCompare(b.meta.source) ||
  a.meta.group.localeCompare(b.meta.group) ||
  a.meta.path.localeCompare(b.meta.path)
);

export const pages = rawPages;

export const indexJson = {
  version: 1,
  generated: "2026-12-25T06:30:00+00:00",
  withheld: 2,
  pages: rawPages.map((p) => p.meta),
};

export const searchNotesJson = {
  version: 1,
  texts: Object.fromEntries(
    rawPages.filter((p) => p.meta.kind === "note").map((p) => [p.meta.id, p.plain])
  ),
};

export const searchLogsJson = {
  version: 1,
  texts: Object.fromEntries(
    rawPages.filter((p) => p.meta.kind !== "note").map((p) => [p.meta.id, p.plain])
  ),
};

export const pageBodies = new Map(rawPages.map((p) => [p.meta.id, p.body]));
