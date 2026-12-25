import path from "node:path";
import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { indexJson, pages } from "./fixtures.mjs";

function pageByPath(source: string, relPath: string) {
  const found = pages.find((p) => p.meta.source === source && p.meta.path === relPath);
  if (!found) throw new Error(`Missing fixture page: ${source}/${relPath}`);
  return found.meta;
}

const ARCH = pageByPath("memory", "projects/alpha--service/architecture.md");
const SUB_NOTE = pageByPath("memory", "projects/alpha--service/sub/子筆記.md");
const SAME_ALPHA = pageByPath("memory", "projects/alpha--service/same-name.md");
const SAME_KB = pageByPath("kb", "架構/same-name.md");
const TARGET = pageByPath("memory", "projects/alpha--service/target.md");
const ROOT_GUIDE = pageByPath("memory", "root-guide.md");
const HANDOFF = pageByPath("memory", "handoff/2026-12-25-deploy.md");
const XSS = pageByPath("kb", "前端/xss-sample.md");

async function trackErrors(page: Page) {
  const cspViolations: string[] = [];
  const pageErrors: string[] = [];
  const consoleCsp: string[] = [];

  await page.addInitScript(() => {
    const list: string[] = [];
    (window as unknown as { __cspViolations: string[] }).__cspViolations = list;
    document.addEventListener("securitypolicyviolation", (event) => {
      list.push(`${event.violatedDirective}: ${event.blockedURI}`);
    });
  });

  page.on("pageerror", (err) => pageErrors.push(err.message));
  page.on("console", (msg) => {
    if (msg.type() === "error" && /content security policy|csp/i.test(msg.text())) {
      consoleCsp.push(msg.text());
    }
  });

  return async () => {
    const collected = await page.evaluate(
      () => (window as unknown as { __cspViolations?: string[] }).__cspViolations ?? []
    );
    cspViolations.push(...collected);
    expect(cspViolations, `CSP violations: ${cspViolations.join("; ")}`).toEqual([]);
    expect(consoleCsp, `Console CSP errors: ${consoleCsp.join("; ")}`).toEqual([]);
    expect(pageErrors, `Page errors: ${pageErrors.join("; ")}`).toEqual([]);
  };
}

test("首頁顯示最近筆記、側欄樹狀分類、交接日誌預設收合與頁尾提示", async ({ page }) => {
  const assertClean = await trackErrors(page);
  await page.goto("/");

  await expect(page.getByRole("heading", { level: 1, name: "最近更新" })).toBeVisible();
  const mainRecent = page.locator("#main .view-container > .note-list");
  await expect(mainRecent).toContainText(ARCH.title);
  await expect(mainRecent).not.toContainText(HANDOFF.title);

  // 側欄來源 → 群組 → 頁面
  const sidebar = page.locator("#sidebar");
  await expect(sidebar).toContainText("共用記憶");
  await expect(sidebar).toContainText("alpha/service");
  await expect(sidebar).toContainText("kb");
  await expect(sidebar.locator("details.sidebar-logs")).not.toHaveAttribute("open", "");
  await expect(page.locator("#main details.home-logs")).not.toHaveAttribute("open", "");

  // 頁尾顯示產生時間與 withheld 筆數
  const footer = page.locator(".site-footer");
  await expect(footer).toContainText("資料產生時間");
  await expect(footer).toContainText("有 2 篇因為疑似含憑證沒有放上來");

  await assertClean();
});

test("withheld 為 0 時頁尾不顯示疑似憑證提示", async ({ page }) => {
  const assertClean = await trackErrors(page);
  await page.route("**/data/index.json", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json; charset=utf-8",
      body: JSON.stringify({ ...indexJson, withheld: 0 }),
    });
  });
  await page.goto("/");
  await expect(page.locator(".site-footer")).toContainText("資料產生時間");
  await expect(page.locator(".site-footer")).not.toContainText("疑似含憑證");
  await assertClean();
});

test("搜尋支援中文多詞、高亮片段、/ 快捷鍵與延遲載入 search-logs.json", async ({ page }) => {
  const assertClean = await trackErrors(page);
  let logRequests = 0;
  page.on("request", (req) => {
    if (req.url().includes("/data/search-logs.json")) logRequests += 1;
  });

  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1, name: "最近更新" })).toBeVisible();

  await page.keyboard.press("/");
  const searchInput = page.locator("#search-input");
  await expect(searchInput).toBeFocused();

  await searchInput.fill("架構 同步");
  const results = page.locator("#main .result-list");
  await expect(results.locator(".row-title")).toContainText([ARCH.title]);
  await expect(results.locator(".row-title")).not.toContainText([TARGET.title]);
  await expect(results.locator("mark").first()).toBeVisible();
  expect(logRequests).toBe(0);

  // 未勾選交接與日誌時不抓 search-logs.json
  await searchInput.fill("交接專屬暗號");
  await expect(page.locator("#main")).toContainText("找不到符合的筆記");
  expect(logRequests).toBe(0);

  await page.locator("#search-logs-toggle").check();
  await expect(results).toContainText(HANDOFF.title);
  await expect(results.locator("mark", { hasText: "交接專屬暗號" }).first()).toBeVisible();
  expect(logRequests).toBe(1);

  await assertClean();
});

test("500 篇與約 10MB 文字量時搜尋仍順暢", async ({ page }) => {
  const assertClean = await trackErrors(page);
  const filler = "這是一段用來驗證大量筆記全文搜尋效能的繁體中文測試文字內容。".repeat(235);
  const bigPages = Array.from({ length: 500 }, (_, i) => ({
    id: i.toString(16).padStart(16, "0"),
    source: i % 2 === 0 ? "memory" : "kb",
    path: `perf/note-${i}.md`,
    kind: "note",
    group: `group-${i % 10}`,
    title: i === 423 ? "關鍵效能目標筆記" : `測試筆記 ${i}`,
    name: `note-${i}`,
    summary: "效能測試摘要",
    updated: "2026-12-20",
    bytes: Buffer.byteLength(filler, "utf8"),
  }));
  const bigTexts: Record<string, string> = {};
  for (let i = 0; i < 500; i++) {
    bigTexts[bigPages[i].id] =
      i === 423 ? `${filler} 獨一無二的效能錨點詞彙` : filler;
  }
  const searchPayload = JSON.stringify({ version: 1, texts: bigTexts });
  expect(Buffer.byteLength(searchPayload, "utf8")).toBeGreaterThanOrEqual(10 * 1024 * 1024);

  await page.route("**/data/index.json", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json; charset=utf-8",
      body: JSON.stringify({
        version: 1,
        generated: "2026-12-25T06:30:00+00:00",
        withheld: 0,
        pages: bigPages,
      }),
    })
  );
  await page.route("**/data/search-notes.json", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json; charset=utf-8",
      body: searchPayload,
    })
  );

  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1, name: "最近更新" })).toBeVisible();

  // 先搜一次讓全文載入並完成小寫快取，再計時切換查詢後的搜尋與畫面更新
  await page.locator("#search-input").fill("效能測試摘要");
  await expect(page.locator("#main .result-list")).toBeVisible();

  const start = Date.now();
  await page.locator("#search-input").fill("獨一無二 效能錨點");
  await expect(page.locator("#main .result-list")).toContainText("關鍵效能目標筆記");
  const elapsed = Date.now() - start;
  expect(elapsed).toBeLessThan(1000);

  await assertClean();
});

test("相對 Markdown 連結、百分比編碼、標題錨點與 [[ ]] 維基連結", async ({ page }) => {
  const assertClean = await trackErrors(page);
  await page.goto(`/#/p/${ARCH.id}`);
  const prose = page.locator("#main .prose");
  await expect(prose).toBeVisible();

  // 找不到目標的連結顯示成不能點的文字
  await expect(prose.locator("span.unresolved-link", { hasText: "不存在的說明" })).toBeVisible();
  await expect(prose.locator("span.unresolved-link", { hasText: "不存在的頁" })).toBeVisible();
  await expect(prose.locator("a", { hasText: "不存在的說明" })).toHaveCount(0);
  await expect(prose.locator("a", { hasText: "不存在的頁" })).toHaveCount(0);

  // 中文相對連結
  await prose.locator("a", { hasText: "子筆記" }).first().click();
  await expect(page).toHaveURL(new RegExp(`#/p/${SUB_NOTE.id}$`));
  // ../ 回到上層
  await page.locator("#main .prose a", { hasText: "架構與同步設計" }).click();
  await expect(page).toHaveURL(new RegExp(`#/p/${ARCH.id}$`));

  // % 編碼相對連結
  await page.locator("#main .prose a", { hasText: "編碼子筆記" }).click();
  await expect(page).toHaveURL(new RegExp(`#/p/${SUB_NOTE.id}$`));
  await page.goBack();

  // ../../ 回到 root
  await page.locator("#main .prose a", { hasText: "全域指南" }).click();
  await expect(page).toHaveURL(new RegExp(`#/p/${ROOT_GUIDE.id}$`));
  await page.goBack();

  // [[同名文件]] 優先同 group
  await page.locator("#main .prose a", { hasText: "同名文件" }).click();
  await expect(page).toHaveURL(new RegExp(`#/p/${SAME_ALPHA.id}$`));
  expect(page.url()).not.toContain(SAME_KB.id);
  await page.goBack();

  // [[名稱|顯示]]
  await page.locator("#main .prose a", { hasText: "前往目標顯示名" }).click();
  await expect(page).toHaveURL(new RegExp(`#/p/${TARGET.id}$`));
  await page.goBack();

  // 含 #標題 的連結
  await page.locator("#main .prose a", { hasText: "目標頁第二小節" }).click();
  await expect(page).toHaveURL(new RegExp(`#/p/${TARGET.id}\\?h=`));
  await expect(page.locator("#main .prose h2", { hasText: "小節二" })).toBeInViewport();

  await assertClean();
});

test("惡意 Markdown 不執行腳本、外部圖片改顯示為連結、外部連結含安全屬性", async ({ page }) => {
  const assertClean = await trackErrors(page);
  const externalRequests: string[] = [];
  page.on("request", (req) => {
    if (req.url().includes("example.invalid") || req.url().includes("example.com")) {
      externalRequests.push(req.url());
    }
  });

  await page.goto(`/#/p/${XSS.id}`);
  const prose = page.locator("#main .prose");
  await expect(prose).toBeVisible();

  await expect(prose.locator("script")).toHaveCount(0);
  await expect(prose.locator("[style]")).toHaveCount(0);
  await expect(prose.locator("[onerror], [onload], [onclick]")).toHaveCount(0);
  await expect(prose.locator("a[href^='javascript:']")).toHaveCount(0);
  await expect(prose.locator("img[src*='example.invalid']")).toHaveCount(0);

  const extImgLink = prose.locator("a[href='https://example.invalid/remote.png']");
  await expect(extImgLink).toHaveAttribute("rel", "noopener noreferrer");
  await expect(prose.locator("a[href='https://example.invalid/raw.png']")).toHaveAttribute(
    "rel",
    "noopener noreferrer"
  );
  await expect(prose.locator("a[href='https://example.com/docs']")).toHaveAttribute(
    "rel",
    "noopener noreferrer"
  );

  await prose.getByText("惡意行內樣式").click();
  await prose.getByText("惡意原生連結").click();
  await prose.getByText("惡意馬克連結").click();
  const xssValue = await page.evaluate(() => (window as unknown as { __xss?: number }).__xss);
  expect(xssValue).toBeUndefined();
  expect(externalRequests).toEqual([]);

  await assertClean();
});

test("路由支援上一頁、重新整理與直接開啟書籤", async ({ page }) => {
  const assertClean = await trackErrors(page);
  await page.goto("/");
  await page.locator("#main .note-list a", { hasText: ARCH.title }).click();
  await expect(page).toHaveURL(new RegExp(`#/p/${ARCH.id}$`));
  await expect(page.getByRole("heading", { level: 1, name: ARCH.title })).toBeVisible();

  await page.locator("#sidebar a", { hasText: ROOT_GUIDE.title }).click();
  await expect(page).toHaveURL(new RegExp(`#/p/${ROOT_GUIDE.id}$`));
  await expect(page.getByRole("heading", { level: 1, name: ROOT_GUIDE.title })).toBeVisible();

  await page.reload();
  await expect(page.getByRole("heading", { level: 1, name: ROOT_GUIDE.title })).toBeVisible();

  await page.goBack();
  await expect(page).toHaveURL(new RegExp(`#/p/${ARCH.id}$`));
  await expect(page.getByRole("heading", { level: 1, name: ARCH.title })).toBeVisible();

  await page.goBack();
  await expect(page.getByRole("heading", { level: 1, name: "最近更新" })).toBeVisible();

  await assertClean();
});

test("手機寬度 390px 無橫向捲動且目錄預設收合", async ({ page }) => {
  const assertClean = await trackErrors(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");

  await expect(page.getByRole("heading", { level: 1, name: "最近更新" })).toBeVisible();
  const menuBtn = page.locator("#menu-toggle");
  await expect(menuBtn).toBeVisible();
  await expect(menuBtn).toHaveAttribute("aria-expanded", "false");

  const homeOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth <= window.innerWidth
  );
  expect(homeOverflow).toBe(true);

  await menuBtn.click();
  await expect(menuBtn).toHaveAttribute("aria-expanded", "true");
  await expect(page.locator("#sidebar")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(menuBtn).toHaveAttribute("aria-expanded", "false");

  await page.goto(`/#/p/${ARCH.id}`);
  await expect(page.locator("#main .prose")).toBeVisible();
  const articleOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth <= window.innerWidth
  );
  expect(articleOverflow).toBe(true);

  await page.locator("#search-input").fill("架構");
  await expect(page.locator("#main .result-list")).toContainText(ARCH.title);
  const searchOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth <= window.innerWidth
  );
  expect(searchOverflow).toBe(true);

  await assertClean();
});

test("登入過期（401、403、轉向登入頁）與載入失敗提示", async ({ page }) => {
  const assertClean = await trackErrors(page);

  await page.route("**/data/index.json", (route) =>
    route.fulfill({ status: 401, contentType: "text/plain", body: "Unauthorized" })
  );
  await page.goto("/");
  await expect(page.locator("#banner")).toContainText("登入已過期");
  await expect(page.locator("#banner")).toContainText("重新整理頁面");

  await page.unroute("**/data/index.json");
  await page.route("**/data/pages/*.md", (route) =>
    route.fulfill({ status: 403, contentType: "text/plain", body: "Forbidden" })
  );
  await page.goto(`/#/p/${ARCH.id}`);
  await expect(page.locator("#banner")).toContainText("登入已過期");
  await expect(page.locator("#banner")).toContainText("重新整理頁面");

  await page.unroute("**/data/pages/*.md");
  await page.route("**/data/index.json", (route) =>
    route.fulfill({
      status: 302,
      headers: { Location: "https://team.cloudflareaccess.com/cdn-cgi/access/login" },
      body: "",
    })
  );
  await page.goto("/");
  await expect(page.locator("#banner")).toContainText("登入已過期");
  await expect(page.locator("#banner")).toContainText("重新整理頁面");

  await page.unroute("**/data/index.json");
  await page.route("**/data/index.json", (route) =>
    route.fulfill({ status: 500, contentType: "text/plain", body: "Server Error" })
  );
  await page.goto("/");
  await expect(page.locator("#banner")).toContainText("500");
  await expect(page.locator("#banner button", { hasText: "重試" })).toBeVisible();

  await assertClean();
});

test("部署在子路徑底下時資源與資料皆以相對路徑載入", async ({ page }) => {
  const assertClean = await trackErrors(page);
  const rootDataRequests: string[] = [];
  page.on("request", (req) => {
    const pathname = new URL(req.url()).pathname;
    if (pathname.startsWith("/data/") || pathname.startsWith("/assets/")) {
      rootDataRequests.push(pathname);
    }
  });

  await page.goto("/preview-rand/");
  await expect(page.getByRole("heading", { level: 1, name: "最近更新" })).toBeVisible();
  await page.locator("#main .view-container > .note-list a", { hasText: ARCH.title }).click();
  await expect(page.locator("#main .prose")).toBeVisible();

  await page.locator("#search-input").fill("架構 同步");
  await expect(page.locator("#main .result-list")).toContainText(ARCH.title);
  expect(rootDataRequests).toEqual([]);

  await assertClean();
});

if (process.env.READER_SHOTS_DIR) {
  const shotsDir = process.env.READER_SHOTS_DIR;
  test("擷取桌機與手機深淺色截圖", async ({ page }) => {
    const assertClean = await trackErrors(page);

    await page.setViewportSize({ width: 1280, height: 800 });
    await page.emulateMedia({ colorScheme: "light" });
    await page.goto("/");
    await expect(page.getByRole("heading", { level: 1, name: "最近更新" })).toBeVisible();
    await page.screenshot({ path: path.join(shotsDir, "desktop-light-home.png"), fullPage: true });

    await page.goto(`/#/p/${ARCH.id}`);
    await expect(page.locator("#main .prose")).toBeVisible();
    await page.screenshot({ path: path.join(shotsDir, "desktop-light-article.png"), fullPage: true });

    await page.emulateMedia({ colorScheme: "dark" });
    await page.screenshot({ path: path.join(shotsDir, "desktop-dark-article.png"), fullPage: true });

    await page.emulateMedia({ colorScheme: "light" });
    await page.locator("#search-input").fill("架構 同步");
    await expect(page.locator("#main .result-list")).toContainText(ARCH.title);
    await page.screenshot({ path: path.join(shotsDir, "desktop-light-search.png"), fullPage: true });

    await page.emulateMedia({ colorScheme: "dark" });
    await page.screenshot({ path: path.join(shotsDir, "desktop-dark-search.png"), fullPage: true });

    await page.emulateMedia({ colorScheme: "light" });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator("#search-clear").click();
    await page.locator("#search-input").blur();
    await page.goto(`/#/p/${ARCH.id}`);
    await expect(page.locator("#main .prose")).toBeVisible();
    await page.screenshot({ path: path.join(shotsDir, "mobile-light-article.png"), fullPage: true });

    await page.emulateMedia({ colorScheme: "dark" });
    await page.screenshot({ path: path.join(shotsDir, "mobile-dark-article.png"), fullPage: true });

    await page.emulateMedia({ colorScheme: "light" });
    await page.locator("#menu-toggle").click();
    await expect(page.locator("#sidebar")).toBeVisible();
    await expect.poll(async () => (await page.locator("#sidebar").boundingBox())?.x ?? -1).toBe(0);
    await page.screenshot({
      path: path.join(shotsDir, "mobile-light-drawer.png"),
      animations: "disabled",
    });

    await assertClean();
  });
}

test("可以裝到主畫面並全螢幕開啟", async ({ page }) => {
  const assertClean = await trackErrors(page);
  for (const base of ["/", "/preview-rand/"]) {
    await page.goto(base);
    // Access 靠 cookie 認人:少了這個屬性,瀏覽器抓 manifest 時不帶 cookie,只會拿到登入頁
    await expect(page.locator('link[rel="manifest"]')).toHaveAttribute("crossorigin", "use-credentials");
    const cdp = await page.context().newCDPSession(page);
    const { url, errors, data } = await cdp.send("Page.getAppManifest");
    expect(errors).toEqual([]);
    const manifest = JSON.parse(data ?? "{}");
    expect(manifest.display).toBe("fullscreen");
    const home = new URL(base, page.url()).href;
    expect(new URL(manifest.start_url, url).href).toBe(home);
    expect(new URL(manifest.scope, url).href).toBe(home);
    for (const icon of manifest.icons) {
      const reply = await page.request.get(new URL(icon.src, url).href);
      expect(reply.headers()["content-type"]).toBe("image/png");
      const bytes = await reply.body();
      expect(`${bytes.readUInt32BE(16)}x${bytes.readUInt32BE(20)}`).toBe(icon.sizes);
    }
    const { installabilityErrors } = await cdp.send("Page.getInstallabilityErrors");
    // 測試用的無痕視窗本來就不能安裝,其他原因一個都不該有
    expect(installabilityErrors.map((e) => e.errorId).filter((id) => id !== "in-incognito")).toEqual([]);
  }
  await assertClean();
});
