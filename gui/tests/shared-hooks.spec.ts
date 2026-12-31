import { expect, test } from "@playwright/test";
import { boot } from "./mock-bridge";

test("acg 內建的開場提醒列在共用 hook 裡，標成內建並顯示 Codex 的信任狀態", async ({ page }) => {
  await boot(page);
  await page.evaluate(() => {
    const api = window.pywebview!.api;
    const original = api.memory_info;
    api.memory_info = async (...args) => ({
      ...await original(...args),
      shared_hooks: [
        { name: "acg-notices-codex", event: "SessionStart", matcher: "", codex: "",
          agy: "沒有分享給它", codex_untrusted: [".codex"], builtin: true },
        { name: "acg-notices-agy", event: "SessionStart", matcher: "", codex: "沒有分享給它",
          agy: "", codex_untrusted: [], builtin: true },
      ],
    });
  });
  await page.locator("#automation-open").click();
  const items = page.locator("#shared-hooks-list li");
  await expect(items).toHaveCount(2);
  await expect(items.nth(0)).toContainText("acg-notices-codex");
  await expect(items.nth(0)).toContainText("acg 內建");
  await expect(items.nth(0)).toContainText("請在 Codex（.codex）用 /hooks 審查");
  await expect(items.nth(1)).toContainText("Antigravity ✓");
  // 只有內建的時候，還是要告訴使用者怎麼分享自己的
  await expect(page.locator("#shared-hooks-hint")).toContainText("acg hooks share");
});

test("側欄 hook 顯示 herdr 安裝條件", async ({ page }) => {
  await boot(page);
  await page.evaluate(() => {
    const api = window.pywebview!.api;
    const original = api.memory_info;
    api.memory_info = async (...args) => ({
      ...await original(...args),
      shared_hooks: [
        { name: "acg-sidebar-codex-model", event: "PostModelRequest", matcher: "", codex: "",
          agy: "沒有分享給它", codex_untrusted: [], builtin: true },
      ],
    });
  });
  await page.locator("#automation-open").click();
  const item = page.locator("#shared-hooks-list li");
  await expect(item).toContainText("找得到 herdr 時依 context／用量更新側欄顏色");
  await expect(item).not.toContainText("跟著記憶開關");
});

test("待審的 hook 列出帳號與外掛名稱，核准完的帳號不列", async ({ page }) => {
  await boot(page);
  await page.evaluate(() => {
    window.pywebview!.api.codex_hook_review = async () => [
      { home: ".codex-set", waiting: ["外掛 tool@market（sessionStart、stop）"] },
      { home: ".codex-csl", waiting: [] },
      { home: ".codex", waiting: null },
    ];
  });
  await page.locator("#automation-open").click();
  const items = page.locator("#codex-review-list li");
  await expect(items).toHaveCount(2);
  await expect(items.nth(0)).toContainText("Codex（.codex-set）有 hook 待審：外掛 tool@market（sessionStart、stop）");
  await expect(items.nth(1)).toContainText("Codex（.codex）問不到");
});
