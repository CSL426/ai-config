import { expect, test } from "@playwright/test";
import { boot, calls, queue } from "./mock-bridge";

const success = { code: 0, output: "完成", error: null, backup_path: null, recovery_required: false };
const projectInfo = {
  ...success, data_root: "/tmp/data/memory", shared_path: "/tmp/shared-memory",
  shared_status: "ok", tracked: true, git_status: "dirty", changed_paths: [], entries: [],
  project: { root: "/tmp/project", key: "owner--project", stable: true,
    memory_path: "/tmp/memory/projects/owner--project", journal_path: "/tmp/project/.remember",
    journal_status: "adopted", remember_installed: false },
  actions: {
    enable: { allowed: true, reason: "" }, disable: { allowed: true, reason: "" },
    adopt: { allowed: false, reason: "remember 未安裝" },
    release: { allowed: true, reason: "" }, push: { allowed: true, reason: "" },
  },
  locations: [{ label: "專案日誌", path: "/tmp/project/.remember", token: "location-project" }],
};

async function applyPreview(page: Parameters<typeof boot>[0]) {
  await page.locator("[data-cmd=apply]").click();
  await page.locator("#category-settings").check();
  await page.locator("#apply-preview").click();
  await expect(page.locator("#confirm")).toBeVisible();
}

test("套用預設空選、交集傳遞與取消後關閉重設", async ({ page }) => {
  await boot(page);
  await page.locator("[data-tool=codex]").click();
  await page.locator("[data-cmd=apply]").click();
  await expect(page.locator("#apply-preview")).toBeDisabled();
  await expect(page.locator("#category-settings")).not.toBeChecked();
  await page.locator("#category-skills").check();
  await page.locator("#apply-preview").click();
  expect((await calls(page, "preview_apply"))[0].args).toEqual(["codex", "skills"]);
  await expect(page.locator("#confirm-yes")).toContainText("獨立技能");
  await expect(page.locator("#preview-changes")).toContainText("/tmp/tools/CLAUDE.md");
  await expect(page.locator("#confirm-text")).toBeFocused();
  await page.locator("#confirm-no").click();
  expect((await calls(page, "cancel_preview"))[0].args).toEqual(["apply-first"]);
  await expect(page.locator("#apply-preview")).toBeFocused();
  await page.locator("#apply-back").click();
  await page.locator("[data-cmd=apply]").click();
  await expect(page.locator("#category-skills")).not.toBeChecked();
  await expect(page.locator("#apply-preview")).toBeDisabled();
  expect(await calls(page, "confirm_apply")).toHaveLength(0);
  expect((await calls(page, "run")).filter(call => call.args[0] === "apply")).toHaveLength(0);
});

test("空變更顯示已一致且不確認，文字差異不當 HTML 執行", async ({ page }) => {
  await boot(page, { preview_apply: [{ ...success, output: "<img src=x onerror=alert(1)>",
    token: "", needs_confirmation: false, scope: { tool: "all", category: "all" },
    changes: [], warnings: [] }] });
  await page.locator("[data-cmd=apply]").click();
  await page.locator("#category-settings").check();
  await page.locator("#category-skills").check();
  await page.locator("#apply-preview").click();
  expect((await calls(page, "preview_apply"))[0].args).toEqual(["all", "all", false]);
  await expect(page.locator("#output-state")).toHaveText("已一致");
  await expect(page.locator("#confirm")).toBeHidden();
  await expect(page.locator("#output-body img")).toHaveCount(0);
  await expect(page.locator("#output-body")).toContainText("<img");
});

test("Herdr 可獨立預覽", async ({ page }) => {
  await boot(page);
  await page.locator("[data-cmd=apply]").click();
  await page.locator("#category-herdr").check();
  await page.locator("#apply-preview").click();
  expect((await calls(page, "preview_apply"))[0].args).toEqual(["all", "herdr"]);
});

test("BUSY 保留 token，STALE_PREVIEW 消耗並顯示錯誤", async ({ page }) => {
  await boot(page, { confirm_apply: [
    { ...success, code: 1, error: "BUSY", output: "另一操作執行中" },
    { ...success, code: 1, error: "STALE_PREVIEW", output: "來源已變更" },
  ] });
  await applyPreview(page);
  await page.locator("#confirm-yes").click();
  await expect(page.locator("#confirm")).toBeVisible();
  await expect(page.locator("#confirm-text")).toContainText("仍有效");
  await page.locator("#confirm-yes").click();
  await expect(page.locator("#confirm")).toBeHidden();
  await expect(page.locator("#output-body")).toContainText("STALE_PREVIEW");
  expect((await calls(page, "confirm_apply")).map(call => call.args)).toEqual([["apply-first"], ["apply-first"]]);
  expect(await calls(page, "cancel_preview")).toHaveLength(0);
});

test("取消失敗保留預覽，執行中停用範圍與取消", async ({ page }) => {
  await boot(page, { cancel_preview: [{ ...success, code: 1, error: "BUSY", output: "請稍後取消" }] });
  await applyPreview(page);
  await page.locator("#confirm-no").click();
  await expect(page.locator("#confirm")).toBeVisible();
  await expect(page.locator("#output-body")).toContainText("BUSY");
  await page.evaluate(() => {
    window.pywebview!.api.confirm_apply = () => new Promise(resolve => {
      Object.assign(window, { finishApply: () => resolve({ code: 0, output: "套用完成", error: null, backup_path: null, recovery_required: false }) });
    });
  });
  await page.locator("#confirm-yes").click();
  await expect(page.locator("#output-back")).toBeDisabled();
  await expect(page.locator("#category-settings")).toBeDisabled();
  await page.evaluate(() => (window as unknown as { finishApply: () => void }).finishApply());
  await expect(page.locator("#output-back")).toBeEnabled();
});

test("下載永遠 all、不自動套用，提供後續預覽", async ({ page }) => {
  await boot(page);
  await page.locator("[data-tool=codex]").click();
  await expect(page.locator(".command-hint")).toContainText("共用記憶會立即更新");
  await page.locator("[data-cmd=pull]").click();
  await expect(page.locator("#pull-apply")).toBeVisible();
  expect((await calls(page, "run")).map(call => call.args)).toContainEqual(["pull", "all"]);
  expect(await calls(page, "preview_apply")).toHaveLength(0);
  await page.locator("#pull-apply").click();
  await expect(page.locator("#apply-preview")).toBeDisabled();
});

test("記憶入口區分安裝與 runtime、未選專案停用、開啟使用位置 token", async ({ page }) => {
  await page.setViewportSize({ width: 640, height: 480 });
  await boot(page);
  await page.locator("#memory-open").click();
  await expect(page.locator("#memory-entries")).toContainText("規則已安裝，請開新會話驗證");
  await expect(page.locator("#memory-entries")).toContainText("override 遮蔽入口");
  await expect(page.locator("[data-memory-action=adopt]")).toBeDisabled();
  await expect(page.locator("[data-memory-action=release]")).toBeDisabled();
  await page.locator("#memory-locations button").click();
  expect((await calls(page, "open_memory_location"))[0].args).toEqual(["location-global"]);
  expect(await page.locator("#memory-panel").evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  await page.locator("[data-memory-action=enable]").click();
  expect((await calls(page, "preview_memory"))[0].args).toEqual(["enable"]);
  await page.locator("#confirm-no").click();
  expect((await calls(page, "cancel_preview"))[0].args).toEqual(["memory-first"]);
});

test("原生選專案後取消保留專案，無 remember 仍可 release", async ({ page }) => {
  await boot(page);
  await page.locator("#project-open").click();
  await queue(page, "select_project", { ...success, cancelled: false,
    project_token: "project-issued", root: "/tmp/project", memory_root: "/tmp/project",
    key: "owner--project", stable: true });
  await queue(page, "memory_info", projectInfo);
  await page.locator("#project-select").click();
  await expect(page.locator("#memory-project")).toContainText("owner--project");
  // 選一次專案,記憶與部署都拿同一個 token
  expect((await calls(page, "memory_info")).at(-1)?.args).toEqual(["project-issued"]);
  expect((await calls(page, "deploy_info")).at(-1)?.args).toEqual(["project-issued"]);
  await page.locator("#project-select").click();
  await expect(page.locator("#memory-project")).toContainText("owner--project");
  await expect(page.locator("[data-memory-action=adopt]")).toBeDisabled();
  await expect(page.locator("[data-memory-action=release]")).toBeEnabled();
  await page.locator("[data-memory-action=release]").click();
  expect((await calls(page, "preview_memory"))[0].args).toEqual(["release", "project-issued"]);
  await expect(page.locator("#confirm-text")).toContainText("其他機器");
  await page.locator("#confirm-yes").click();
  expect((await calls(page, "confirm_memory"))[0].args).toEqual(["memory-first"]);
  expect(await calls(page, "confirm_push")).toHaveLength(0);
});

test("上傳記憶顯示完整 commit 範圍且 confirmation 綁 memory", async ({ page }) => {
  await boot(page, { preview_push: [{ ...success, token: "memory-push", needs_confirmation: true,
    scope: "memory", changed_paths: ["memory/MEMORY.md"], outgoing_commits: ["abc123 memory update", "def456 prior commit"] }] });
  await page.locator("#memory-open").click();
  await page.locator("#memory-push").click();
  expect((await calls(page, "preview_push"))[0].args).toEqual(["memory"]);
  await expect(page.locator("#output-body")).toContainText("def456 prior commit");
  await expect(page.locator("#confirm-text")).not.toContainText("已收集本機設定");
  await page.locator("#confirm-yes").click();
  expect((await calls(page, "confirm_push"))[0].args).toEqual(["memory", "memory-push"]);
});

test("上傳記憶的預覽蓋在記憶頁上，關掉後停在原位", async ({ page }) => {
  await page.setViewportSize({ width: 880, height: 480 });
  await boot(page);
  await page.locator("#memory-open").click();
  await expect(page.locator("#memory-summary")).toContainText("已納入 Git");
  await page.locator("#memory-push").scrollIntoViewIfNeeded();
  const scrolled = await page.locator(".app").evaluate(el => el.scrollTop);
  await page.locator("#memory-push").click();
  await expect(page.locator("#confirm")).toBeVisible();
  // 原頁不被換掉,只是不能操作
  await expect(page.locator("#memory-panel")).toBeVisible();
  expect(await page.locator("#memory-panel").evaluate(el => el.inert)).toBe(true);
  // 兩行差異不該撐出整頁高的主控台
  const sheet = await page.locator("#output").boundingBox();
  expect(sheet!.height).toBeLessThan(480 * 0.85 + 1);
  await page.locator("#confirm-no").click();
  await expect(page.locator("#output")).toBeHidden();
  await expect(page.locator("#memory-push")).toBeFocused();
  expect(await page.locator(".app").evaluate(el => el.scrollTop)).toBe(scrolled);
  expect(await page.locator("#memory-panel").evaluate(el => el.inert)).toBe(false);
});

test("會執行的東西列在差異最上面，內容不當 HTML 執行", async ({ page }) => {
  const consent = [
    { kind: "script", label: "會執行的程式檔", title: "技能 deploy", change: "新增",
      tools: ["Claude Code", "Codex"], details: ["run.py"] },
    { kind: "mcp", label: "MCP 伺服器", title: "demo", change: "修改",
      tools: ["Claude Code"], details: ["<img src=x onerror=alert(1)>"] },
  ];
  await boot(page, { preview_apply: [{ ...success, token: "apply-consent", needs_confirmation: true,
    scope: { tool: "codex", category: "settings" }, warnings: [], consent,
    changes: [{ category: "settings", tool: "codex", operation: "modify", source: "/tmp/data/AGENTS.md",
      destination: "/tmp/tools/AGENTS.md", physical_target: null, shared: false, reason: "規則" }] }] });
  await applyPreview(page);
  const list = page.locator("#preview-changes");
  const section = list.locator("> *").first();
  await expect(section).toHaveClass("preview-consent");
  await expect(section).toContainText("會裝上 2 項");
  await expect(section).toContainText("技能 deploy（新增，Claude Code、Codex）");
  await expect(section).toContainText("run.py");
  await expect(section).toContainText("<img");
  await expect(list.locator("img")).toHaveCount(0);
  await expect(list).toContainText("/tmp/tools/AGENTS.md");
});

test("沒有會執行的東西時不多顯示一段", async ({ page }) => {
  await boot(page);
  await applyPreview(page);
  await expect(page.locator(".preview-consent")).toHaveCount(0);
});
