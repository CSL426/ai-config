export type RememberHost = "codex" | "agy";
export interface RememberHostState {
  available: boolean; installed: boolean; version: string;
  trusted: boolean | null; detail: string;
}

/** Python 端 GuiApi(ai_config/gui_api.py)的型別契約 — 前後端唯一介面。 */

export type AcgCommand = "status" | "apply" | "pull" | "push";

export interface AcgInfo {
  version: string;
  build_commit: string;
  repo: string;
  provider: "git" | "gdrive";
  tools: string[];
  configured: boolean;
  config_error: string;
}

/** 新機器或第一台還差哪一步;首頁的「下一步」卡片照它顯示。 */
export interface OnboardingInfo {
  configured: boolean;
  repo_empty: boolean;
  applied: boolean;
  memory: boolean;
  autopush: boolean;
  autoupdate: boolean;
}

export interface RunResult {
  code: number;
  output: string;
}

export type ToolScope = "all" | "claude" | "codex" | "agy";
export type ApplyCategory = "settings" | "skills" | "herdr" | "all";
export type MemoryAction = "enable" | "disable" | "adopt" | "release";
export type PushScope = ToolScope | "memory";
export type ErrorCode = "INVALID_ARGUMENT" | "NOT_CONFIGURED" | "BUSY"
  | "UNSAFE_PATH" | "CONFLICT" | "STALE_PREVIEW" | "GIT_BLOCKED"
  | "IO_ERROR" | "ROLLBACK_FAILED";
export interface OperationResult extends RunResult {
  error: ErrorCode | null;
  backup_path: string | null;
  recovery_required: boolean;
}
export interface ProjectSelection extends RunResult {
  error: ErrorCode | null;
  cancelled: boolean;
  project_token: string | null;
  /** 選的資料夾本身,部署寫在這裡。 */
  root: string | null;
  /** 專案記憶所屬的根目錄;worktree 會指回主 checkout。 */
  memory_root: string | null;
  key: string | null;
  stable: boolean;
}
export interface MemoryLocation {
  label: string;
  path: string;
  token: string;
}
export interface MemoryPermission { allowed: boolean; reason: string; }
export interface MemoryInfo extends RunResult {
  error: ErrorCode | null;
  data_root: string;
  shared_path: string;
  shared_status: "missing" | "ok" | "conflict";
  tracked: boolean;
  git_status: "clean" | "dirty" | "untracked";
  changed_paths: string[];
  index_unlisted: string[];
  index_dangling: string[];
  secret_notes: string[];
  /** 同步時合併不了、另存在原檔旁邊的筆記副本(memory/… 路徑)。舊版後端沒有這欄。 */
  conflict_copies?: string[];
  /** 全域或專案索引裡被兩行以上指到的筆記。舊版後端沒有這欄。 */
  index_duplicated?: string[];
  /** 超過 memory_note_size_warn_kb 的筆記,含大小。舊版後端沒有這欄。 */
  large_notes?: string[];
  /** repo 名稱相同、可能是同一個專案的鍵,以「 ↔ 」連起來。舊版後端沒有這欄。 */
  duplicate_keys?: string[];
  autopush: {
    installed: boolean; last_push: string; reason: string;
    /** 每晚排程在不在;自動上傳關了、只開自動更新時也是 true。 */
    scheduled?: boolean;
    /** 排程上次沒推成的時間與原因;成功推一次就清掉。 */
    last_failure?: { when: string; reason: string; paths: string[] } | null;
    slot: string; host: string; others: { host: string; slot: string }[];
  };
  /** 每天自動更新與封存的設定，以及上次各步驟的結果。 */
  autoupdate?: {
    installed: boolean; time: string; last_run: string; tidy?: boolean; restart_sessions?: boolean;
    reload_plugins?: boolean;
    steps: { name: string; before: string; after: string; ok: boolean; note: string; freed?: number; kept?: number; warn?: boolean }[];
  };
  /** `agents rc`:herdr 裡的 Claude 自動開 Remote Control;hook 是這台有沒有裝 SessionStart hook。 */
  remote_control?: { enabled: boolean; hook: boolean };
  keepalive: {
    installed: boolean; times: string[]; model: string;
    ccs: string; recent: string[];
    tools: Record<string, {
      installed: boolean; times: string[]; recent: string[];
      accounts?: Record<string, string>;
      notes?: Record<string, string>;
    }>;
    window?: { start: string; reset: string; drift: string } | null;
  };
  handoffs?: {
    thread: string; project: string; state: string;
    age: string; stale: boolean; summary: string;
  }[];
  handoff_reminder: {
    enabled: boolean; threshold: number; installed: boolean; reason?: string;
  } | null;
  remember_hosts: Record<RememberHost, RememberHostState> | null;
  /** Claude Code 寫一次、apply 投影給 Codex 與 Antigravity 的 hook;codex/agy 是收不到的原因,空字串表示收得到。 */
  shared_hooks?: { name: string; event: string; matcher: string; codex: string; agy: string; codex_untrusted: string[]; builtin?: boolean }[];
  entries: {
    tool: Exclude<ToolScope, "all">;
    status: "missing" | "installed" | "blocked";
    reason: string;
    path: string;
    cli_installed: boolean;
  }[];
  project: {
    root: string;
    key: string;
    stable: boolean;
    memory_path: string;
    journal_path: string;
    journal_status: string;
    remember_installed: boolean;
  } | null;
  actions: Record<MemoryAction | "push", MemoryPermission>;
  locations: MemoryLocation[];
}
export interface PreviewChange {
  category: string;
  tool: string;
  operation: string;
  source: string | null;
  destination: string;
  physical_target: string | null;
  shared: boolean;
  reason: string;
}
export type DeployKind = "skill" | "claude" | "plugin" | "memory";
export interface DeployItem { name: string; note: string; kind: DeployKind; }
export interface DeployedSummary { files: number; plugins: string[]; memory: boolean; paths: string[]; }
export interface DeployInfo extends RunResult {
  error: ErrorCode | null;
  items: DeployItem[];
  root: string | null;
  deployed: DeployedSummary | null;
}
/** Something this apply installs that can run, or that loosens a permission. */
export interface ConsentItem {
  kind: "script" | "hook" | "command" | "mcp" | "plugin" | "permission";
  label: string;
  title: string;
  change: string;
  tools: string[];
  details: string[];
}
export interface ChangePreview extends RunResult {
  error: ErrorCode | null;
  token: string;
  needs_confirmation: boolean;
  scope: { tool?: ToolScope; category?: ApplyCategory; action?: MemoryAction | "deploy" | "skill-sync" | "undeploy"; project_key?: string | null };
  changes: PreviewChange[];
  warnings: string[];
  consent?: ConsentItem[];
}
export interface PushPreview extends RunResult {
  error: ErrorCode | null;
  scope: PushScope;
  changed_paths: string[];
  outgoing_commits: string[];
  needs_confirmation: boolean;
  token: string;
}

export interface SkillEntry {
  name: string;
  shared: boolean;
  shareable: boolean;
}

export interface SkillList {
  skills: SkillEntry[];
}

export interface SkillDirectorySelection extends RunResult {
  cancelled: boolean;
  path: string | null;
}

export interface PackageResult {
  code: number;
  output: string;
  zips: string[];
}

export interface UpdateCheck {
  code: number;
  current: string;
  latest: string;
  up_to_date: boolean;
  output: string;
}

export interface PluginToolStatus {
  available: boolean;
  version: string | null;
  homes?: Record<string, string | null>;
}

export interface SettingsInfo {
  provider: string;
  repo: string;
  remote_url: string;
  gdrive_space: string;
  gdrive_folder: string;
  gdrive_folder_url: string;
  signed_in: boolean;
  plugin_status?: Record<"claude" | "codex" | "agy", PluginToolStatus>;
}

export interface GithubAccess {
  /** 正式建置才有瀏覽器登入;沒有時只能用 gh 已登入的帳號 */
  device_login: boolean;
  repository: string;
  installed: boolean;
  logged_in: boolean;
  account: string;
  accounts: string[];
  can_push: boolean | null;
  actionable: boolean;
  lines: string[];
}

export interface GithubLoginStart extends RunResult {
  device_code?: string;
  user_code?: string;
  verification_uri?: string;
  interval?: number;
}

export interface GithubLoginPoll extends RunResult {
  status: "pending" | "done" | "error";
}

interface AcgApi {
  get_info(): Promise<AcgInfo>;
  config_info(): Promise<RunResult>;
  settings_info(): Promise<SettingsInfo>;
  github_access(): Promise<GithubAccess>;
  github_start_login(): Promise<GithubLoginStart>;
  github_terminal_login(): Promise<RunResult>;
  github_poll_login(deviceCode: string, interval: number): Promise<GithubLoginPoll>;
  github_use_account(account: string): Promise<RunResult>;
  relogin_gdrive(): Promise<RunResult>;
  open_data_dir(): Promise<RunResult>;
  run(cmd: AcgCommand, tool?: string): Promise<RunResult>;
  select_project(path?: string): Promise<ProjectSelection>;
  onboarding_info(): Promise<OnboardingInfo>;
  memory_info(projectToken?: string): Promise<MemoryInfo>;
  /** Asks every Codex account, so it takes a second or so; null = Codex could not say. */
  codex_hook_review(): Promise<{ home: string; waiting: string[] | null }[]>;
  set_autopush(wanted: boolean): Promise<OperationResult>;
  set_handoff_reminder(enabled: boolean, threshold: number): Promise<OperationResult>;
  set_remember_host(host: RememberHost, enabled: boolean): Promise<OperationResult>;
  set_autopush_slot(clock: string): Promise<OperationResult>;
  set_autoupdate(wanted: boolean): Promise<OperationResult>;
  set_restart_sessions(wanted: boolean): Promise<OperationResult>;
  set_reload_plugins(wanted: boolean): Promise<OperationResult>;
  set_remote_control(wanted: boolean): Promise<OperationResult>;
  set_keepalive(wanted: boolean, times?: string[], tool?: string): Promise<OperationResult>;
  open_memory_location(locationToken: string): Promise<OperationResult>;
  preview_memory(action: MemoryAction, projectToken?: string): Promise<ChangePreview>;
  confirm_memory(token: string): Promise<OperationResult>;
  preview_apply(tool: ToolScope, category: ApplyCategory, includeHerdr?: boolean): Promise<ChangePreview>;
  confirm_apply(token: string): Promise<OperationResult>;
  cancel_preview(token: string): Promise<OperationResult>;
  deploy_info(projectToken?: string): Promise<DeployInfo>;
  preview_deploy(projectToken: string, names: string[]): Promise<ChangePreview>;
  confirm_deploy(token: string): Promise<OperationResult>;
  preview_undeploy(projectToken: string): Promise<ChangePreview>;
  confirm_undeploy(token: string): Promise<OperationResult>;
  preview_skill_sync(projectToken: string): Promise<ChangePreview>;
  confirm_skill_sync(token: string): Promise<OperationResult>;
  preview_push(scope?: PushScope): Promise<PushPreview>;
  confirm_push(scope: PushScope, token: string): Promise<OperationResult>;
  list_skills(): Promise<SkillList>;
  select_skill_directory(): Promise<SkillDirectorySelection>;
  add_skill(source: string): Promise<RunResult>;
  package_skills(names: string[]): Promise<PackageResult>;
  share_skills(names: string[]): Promise<RunResult>;
  unshare_skills(names: string[]): Promise<RunResult>;
  check_update(): Promise<UpdateCheck>;
  run_update(): Promise<RunResult>;
  setup_repo(repoUrl: string, dataDir?: string, account?: string): Promise<RunResult>;
  setup_gdrive(
    dataDir?: string,
    gdriveFolder?: string,
    gdriveSpace?: string,
  ): Promise<RunResult>;
}

declare global {
  interface Window {
    /** pywebview 於 `pywebviewready` 事件後注入;瀏覽器 dev 模式下不存在。 */
    pywebview?: { api: AcgApi };
  }
}
