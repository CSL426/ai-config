import { expect, test } from "@playwright/test";
import { boot, calls, queue } from "./mock-bridge";

// 畫面用本機時間;固定時區,測試才不會隨執行的機器改變
test.use({ timezoneId: "UTC" });

const success = { code: 0, output: "完成", error: null, backup_path: null, recovery_required: false };

const base = {
  ...success, data_root: "/tmp/data/memory", shared_path: "/tmp/shared-memory",
  shared_status: "ok", tracked: true, git_status: "clean", changed_paths: [], entries: [],
  project: null, locations: [],
  index_unlisted: [], index_dangling: [], secret_notes: [],
  actions: {
    enable: { allowed: true, reason: "" }, disable: { allowed: true, reason: "" },
    adopt: { allowed: false, reason: "" },
    release: { allowed: true, reason: "" }, push: { allowed: true, reason: "" },
  },
  autoupdate: { installed: false, time: "", last_run: "", steps: [] },
};

const ran = {
  installed: true, time: "05:30", last_run: "2026-09-30T05:31:00+00:00",
  steps: [
    { name: "claude", before: "2.1.285", after: "2.1.286", ok: true, note: "", freed: 209715200, kept: 2 },
    { name: "agy", before: "1.2.14", after: "1.2.14", ok: false, note: "Update failed: network" },
    { name: "acg", before: "1.0.101", after: "1.0.101", ok: true, note: "" },
  ],
};

async function openAutomation(page: Parameters<typeof boot>[0], info: object) {
  await queue(page, "memory_info", info);
  await page.locator("#automation-open").click();
}

test("沒排定時開關是關的,也不顯示結果", async ({ page }) => {
  await boot(page);
  await openAutomation(page, base);

  await expect(page.locator("#autoupdate-toggle")).not.toBeChecked();
  await expect(page.locator("#autoupdate-steps-row")).toBeHidden();
  await expect(page.locator("#autoupdate-failure")).toBeHidden();
});

test("已排定時顯示時間與每個工具上次的版本", async ({ page }) => {
  await boot(page);
  await openAutomation(page, { ...base, autoupdate: ran });

  await expect(page.locator("#autoupdate-toggle")).toBeChecked();
  await expect(page.locator("#autoupdate-hint")).toContainText("每晚 05:30 先更新");
  const steps = page.locator("#autoupdate-steps");
  await expect(steps).toContainText("2026-09-30 05:31");
  await expect(steps).toContainText("2.1.285 → 2.1.286（清掉舊執行檔 200 MB）（2 個舊執行檔使用中，下次再清）");
  await expect(steps).toContainText("1.0.101 已是最新");
});

test("有工具沒更新成功時說出是哪個與原因", async ({ page }) => {
  await boot(page);
  await openAutomation(page, { ...base, autoupdate: ran });

  const failure = page.locator("#autoupdate-failure");
  await expect(failure).toBeVisible();
  await expect(failure).toContainText("agy Update failed: network");
  await expect(failure).not.toContainText("claude");
});

test("打開開關會請後端排定", async ({ page }) => {
  await boot(page);
  await openAutomation(page, base);
  await queue(page, "memory_info", { ...base, autoupdate: { ...ran, steps: [] } });

  await page.locator("#autoupdate-toggle").click();
  await expect.poll(async () => (await calls(page, "set_autoupdate")).at(-1)?.args).toEqual([true]);
});

test("只開自動更新時,每晚排程的時間仍然可以改", async ({ page }) => {
  await boot(page);
  await openAutomation(page, {
    ...base,
    autopush: { installed: false, scheduled: true, last_push: "", reason: "",
      slot: "04:20", host: "workstation", others: [] },
    autoupdate: { ...ran, time: "04:20" },
  });

  await expect(page.locator("#autopush-toggle")).not.toBeChecked();
  await expect(page.locator("#autopush-slot-row")).toBeVisible();
  await expect(page.locator("#autopush-slot")).toHaveValue("04:20");
});

test("後端失敗時開關退回原狀", async ({ page }) => {
  await boot(page);
  await openAutomation(page, base);
  await queue(page, "set_autoupdate", { ...success, code: 1, output: "啟用 timer 失敗" });

  await page.locator("#autoupdate-toggle").click();

  await expect(page.locator("#autoupdate-toggle")).not.toBeChecked();
  await expect(page.locator("#automation-feedback")).toContainText("啟用 timer 失敗");
});

test("舊版後端沒有這個欄位時不會壞掉", async ({ page }) => {
  const { autoupdate, ...legacy } = base;
  await boot(page);
  await openAutomation(page, legacy);

  await expect(page.locator("#autoupdate-toggle")).not.toBeChecked();
  await expect(page.locator("#autopush-toggle")).not.toBeChecked();
});

test("沒失敗但沒辦法自動更新的工具也要提醒", async ({ page }) => {
  await boot(page);
  const warned = {
    ...ran,
    steps: [
      { name: "codex", before: "0.156.1", after: "", ok: true, warn: true,
        note: "npm 全域安裝(C:\\npm\\codex.CMD),不自動更新;建議改用官方獨立安裝版" },
      { name: "acg", before: "1.0.110", after: "1.0.110", ok: true, note: "" },
    ],
  };
  await openAutomation(page, { ...base, autoupdate: warned });

  const banner = page.locator("#autoupdate-failure");
  await expect(banner).toBeVisible();
  await expect(banner).toContainText("有工具需要處理");
  await expect(banner).toContainText("codex npm 全域安裝");
  await expect(page.locator("#autoupdate-steps")).toContainText("codex ⚠：npm 全域安裝");
});


test("顯示夜間封存筆數與開關狀態", async ({ page }) => {
  await boot(page);
  await openAutomation(page, {
    ...base,
    autoupdate: {
      ...ran,
      tidy: false,
      steps: [{ name: "Codex 封存", before: "", after: "", ok: true, note: "已封存 2 個 Codex thread" }],
    },
  });

  await expect(page.locator("#autoupdate-hint")).toContainText("夜間 Codex 封存已關閉");
  await expect(page.locator("#autoupdate-steps")).toContainText("已封存 2 個 Codex thread");
});

test("沒排自動更新時重開 session 的開關不能按", async ({ page }) => {
  await boot(page);
  await openAutomation(page, { ...base, autoupdate: { ...ran, installed: false, restart_sessions: false } });

  await expect(page.locator("#restart-sessions-toggle")).toBeDisabled();
});

test("更新後重開 session 的開關跟著自動更新", async ({ page }) => {
  await boot(page);
  await openAutomation(page, { ...base, autoupdate: { ...ran, restart_sessions: false } });
  await queue(page, "memory_info", { ...base, autoupdate: { ...ran, restart_sessions: true } });
  await page.locator("#restart-sessions-toggle").click();

  await expect.poll(async () => (await calls(page, "set_restart_sessions")).at(-1)?.args).toEqual([true]);
  await expect(page.locator("#restart-sessions-toggle")).toBeChecked();
});

test("重開 session 的設定失敗時開關退回原狀", async ({ page }) => {
  await boot(page);
  await openAutomation(page, { ...base, autoupdate: { ...ran, restart_sessions: false } });
  await queue(page, "set_restart_sessions", { ...success, code: 1, output: "寫不進設定" });

  await page.locator("#restart-sessions-toggle").click();

  await expect(page.locator("#restart-sessions-toggle")).not.toBeChecked();
  await expect(page.locator("#automation-feedback")).toContainText("寫不進設定");
});

test("plugin 更新後自動重新載入的開關不綁每晚排程", async ({ page }) => {
  await boot(page);
  await openAutomation(page, { ...base, autoupdate: { ...ran, installed: false, reload_plugins: false } });
  await expect(page.locator("#reload-plugins-toggle")).toBeEnabled();
  await queue(page, "memory_info", { ...base, autoupdate: { ...ran, installed: false, reload_plugins: true } });

  await page.locator("#reload-plugins-toggle").click();

  await expect.poll(async () => (await calls(page, "set_reload_plugins")).at(-1)?.args).toEqual([true]);
  await expect(page.locator("#reload-plugins-toggle")).toBeChecked();
});

test("herdr 裡的 Claude 自動開 Remote Control 的開關", async ({ page }) => {
  await boot(page);
  await openAutomation(page, { ...base, remote_control: { enabled: false, hook: true } });
  await expect(page.locator("#remote-control-toggle")).not.toBeChecked();
  await expect(page.locator("#remote-control-toggle")).toBeEnabled();
  await queue(page, "memory_info", { ...base, remote_control: { enabled: true, hook: true } });

  await page.locator("#remote-control-toggle").click();

  await expect.poll(async () => (await calls(page, "set_remote_control")).at(-1)?.args).toEqual([true]);
  await expect(page.locator("#remote-control-toggle")).toBeChecked();
});

test("沒裝 SessionStart hook 時說新窗格不會自動開", async ({ page }) => {
  await boot(page);
  await openAutomation(page, { ...base, remote_control: { enabled: true, hook: false } });

  await expect(page.locator("#remote-control-toggle")).toBeChecked();
  await expect(page.locator("#remote-control-hint")).toContainText("SessionStart hook");
});

test("Remote Control 的設定失敗時開關退回原狀", async ({ page }) => {
  await boot(page);
  await openAutomation(page, { ...base, remote_control: { enabled: false, hook: true } });
  await queue(page, "set_remote_control", { ...success, code: 1, output: "remote-control.json 格式不正確" });

  await page.locator("#remote-control-toggle").click();

  await expect(page.locator("#remote-control-toggle")).not.toBeChecked();
  await expect(page.locator("#automation-feedback")).toContainText("格式不正確");
});
