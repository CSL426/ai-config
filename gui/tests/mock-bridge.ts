import { expect, type Page } from "@playwright/test";

type Reply = object;
type Call = { method: string; args: unknown[] };

declare global {
  interface Window {
    mockBridge: {
      calls: Call[];
      replies: Record<string, Reply[]>;
    };
  }
}

export const skills = Array.from({ length: 36 }, (_, index) => ({
  name: `skill-${String(index + 1).padStart(2, "0")}-${"long-name-".repeat(9)}end`,
  shared: index % 2 === 0,
  shareable: true,
}));

export async function boot(page: Page, replies: Record<string, Reply[]> = {}, configured = true) {
  await page.addInitScript(({ entries, overrides }) => {
    const success = { code: 0, output: "✓ 完成", error: null, backup_path: null, recovery_required: false };
    const defaults: Record<string, Reply> = {
      get_info: {
        version: "1.0.0", repo: "/tmp/acg-test-data", provider: "gdrive",
        build_commit: "0123456789abcdef0123456789abcdef01234567",
        tools: ["claude", "codex", "agy"], configured: true, config_error: "",
      },
      settings_info: {
        provider: "gdrive", repo: "/tmp/acg-test-data", remote_url: "",
        gdrive_space: "visible", gdrive_folder: "test-config",
        gdrive_folder_url: "https://example.invalid/folder", signed_in: true,
        plugin_status: {
          claude: { available: true, version: "1.0.0" },
          codex: { available: true, version: "1.0.0", homes: { ".codex": "1.0.0" } },
          agy: { available: true, version: "1.0.0" },
        },
      },
      list_skills: { skills: entries },
      select_skill_directory: { ...success, cancelled: false, path: "/tmp/local skills/example" },
      add_skill: success,
      run: {
        code: 0,
        output: "═══ Status: codex ═══\n✓ No differences found",
      },
      preview_push: {
        code: 0, output: "ℹ Configuration changes to commit:\n+ model = example",
        needs_confirmation: true, token: "preview-first",
      },
      confirm_push: success,
      cancel_preview: success,
      preview_apply: {
        ...success, token: "apply-first", needs_confirmation: true,
        scope: { tool: "codex", category: "settings" }, warnings: [],
        changes: [{ category: "settings", tool: "codex", operation: "modify",
          source: "/tmp/data/AGENTS.md", destination: "/tmp/tools/AGENTS.md",
          physical_target: "/tmp/tools/CLAUDE.md", shared: true, reason: "共用規則" }],
      },
      confirm_apply: success,
      preview_memory: {
        ...success, token: "memory-first", needs_confirmation: true,
        scope: { action: "enable" }, warnings: [],
        changes: [{ category: "memory", tool: "claude", operation: "create",
          source: null, destination: "/tmp/tools/CLAUDE.md",
          physical_target: null, shared: false, reason: "新增記憶入口" }],
      },
      confirm_memory: success,
      set_autopush: success,
      set_handoff_reminder: success,
      set_remember_host: success,
      set_autopush_slot: success,
      set_autoupdate: success,
      set_restart_sessions: success,
      set_reload_plugins: success,
      set_remote_control: success,
      set_keepalive: success,
      codex_hook_review: [],
      memory_info: {
        ...success, data_root: "/tmp/data/memory", shared_path: "/tmp/shared-memory",
        shared_status: "ok", tracked: true, git_status: "dirty", changed_paths: ["memory/MEMORY.md"],
        index_unlisted: [], index_dangling: [], secret_notes: [],
        keepalive: { installed: false, times: [], model: "", ccs: "", recent: [] },
        handoff_reminder: { enabled: false, threshold: 70, installed: false },
        remember_hosts: {
          codex: { available: true, installed: false, version: "", trusted: null, detail: "" },
          agy: { available: true, installed: false, version: "", trusted: null, detail: "" },
        },
        autopush: { installed: false, last_push: "", reason: "",
          slot: "", host: "workstation", others: [] },
        entries: [
          { tool: "claude", status: "installed", reason: "", path: "/tmp/CLAUDE.md", cli_installed: true },
          { tool: "codex", status: "blocked", reason: "override 遮蔽入口", path: "/tmp/AGENTS.md", cli_installed: false },
          { tool: "agy", status: "missing", reason: "", path: "/tmp/GEMINI.md", cli_installed: true },
        ],
        project: null,
        actions: {
          enable: { allowed: true, reason: "" }, disable: { allowed: true, reason: "" },
          adopt: { allowed: false, reason: "請先選擇專案" }, release: { allowed: false, reason: "請先選擇專案" },
          push: { allowed: true, reason: "" },
        },
        locations: [{ label: "全域記憶", path: "/tmp/data/memory", token: "location-global" }],
      },
      select_project: {
        ...success, cancelled: true, project_token: null, root: null, memory_root: null,
        key: null, stable: false,
      },
      open_memory_location: success,
      deploy_info: {
        ...success, root: null, deployed: null,
        items: [
          { name: "CLAUDE.md", note: "Claude", kind: "claude" },
          { name: "skills/wiki888", note: "Claude, Codex, agy", kind: "skill" },
          { name: "skills/hallmark", note: "Claude", kind: "skill" },
          { name: "plugins/frontend-design@claude-plugins-official", note: "Claude plugin,全域沒開", kind: "plugin" },
          { name: "memory", note: "Claude, Codex, agy", kind: "memory" },
        ],
      },
      preview_deploy: {
        ...success, token: "deploy-first", needs_confirmation: true,
        scope: { action: "deploy", project_key: "/tmp/project" }, warnings: [],
        changes: [
          { category: "deploy", tool: "Claude", operation: "create", source: "/tmp/data/claude/skills/wiki888",
            destination: "/tmp/project/.claude/skills/wiki888", physical_target: null, shared: false, reason: "新增到專案" },
          { category: "deploy", tool: "Codex, agy", operation: "skip", source: "/tmp/data/claude/shared/both/wiki888",
            destination: "/tmp/project/.agents/skills/wiki888", physical_target: null, shared: false, reason: "專案裡已有不同內容,不覆蓋" },
        ],
      },
      confirm_deploy: success,
      preview_undeploy: {
        ...success, token: "undeploy-first", needs_confirmation: true,
        scope: { action: "undeploy", project_key: "/tmp/project" }, warnings: [],
        changes: [{ category: "deploy", tool: "專案", operation: "delete", source: null,
          destination: "/tmp/project/.claude/skills/wiki888/SKILL.md", physical_target: null, shared: false,
          reason: "部署時放入,內容沒被改過" }],
      },
      confirm_undeploy: success,
      preview_skill_sync: {
        ...success, token: "skill-sync-first", needs_confirmation: true,
        scope: { action: "skill-sync", project_key: "/tmp/project" }, warnings: [],
        changes: [{ category: "deploy", tool: "Claude", operation: "create",
          source: "/tmp/project/.agents/skills/review",
          destination: "/tmp/project/.claude/skills/review", physical_target: null,
          shared: false, reason: "新增給 Claude" }],
      },
      confirm_skill_sync: success,
      package_skills: { ...success, zips: ["/tmp/acg-test-output/skill.zip"] },
      share_skills: success,
      unshare_skills: success,
      check_update: {
        code: 0, current: "1.0.0", latest: "1.0.0", up_to_date: true, output: "",
      },
      run_update: success,
      config_info: { code: 0, output: "provider: gdrive\nsigned in: yes" },
      // 預設是已經上手的機器:卡片不出現,其他測試與截圖不受影響
      onboarding_info: {
        configured: true, repo_empty: false, applied: true,
        memory: true, autopush: true, autoupdate: true,
      },
      open_data_dir: success,
      relogin_gdrive: { code: 0, output: "✓ Google 帳號已重新登入" },
      setup_gdrive: success,
      setup_repo: success,
    };
    window.mockBridge = { calls: [], replies: overrides };
    const api = Object.fromEntries(Object.entries(defaults).map(([method, fallback]) => [
      method,
      async (...args: unknown[]) => {
        window.mockBridge.calls.push({ method, args });
        const reply = window.mockBridge.replies[method]?.shift() ?? fallback;
        if ("reject" in reply) throw new Error(String(reply.reject));
        return reply;
      },
    ]));
    Object.assign(window, { pywebview: { api } });
  }, { entries: skills, overrides: replies });
  await page.goto("/");
  // 未設定時狀態按鈕刻意停用，改等首次設定畫面出現。
  if (configured) await expect(page.locator("[data-cmd=status]")).toBeEnabled();
  else await expect(page.locator("#setup")).toBeVisible();
}

export async function queue(page: Page, method: string, ...replies: Reply[]) {
  await page.evaluate(({ method, replies }) => {
    window.mockBridge.replies[method] = replies;
  }, { method, replies });
}

export async function calls(page: Page, method: string) {
  return page.evaluate((method) =>
    window.mockBridge.calls.filter((call) => call.method === method), method);
}
