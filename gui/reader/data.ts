import { AuthExpiredError, FetchFailureError, type IndexData, type SearchData } from "./types";

const AUTH_EXPIRED_MESSAGE = "登入已過期，重新整理頁面";

let indexCache: IndexData | null = null;
let indexInflight: Promise<IndexData> | null = null;

let notesSearchCache: SearchData | null = null;
let notesSearchInflight: Promise<SearchData> | null = null;

let logsSearchCache: SearchData | null = null;
let logsSearchInflight: Promise<SearchData> | null = null;

const pageCache = new Map<string, string>();
const pageInflight = new Map<string, Promise<string>>();

function isLoginRedirectUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl, window.location.origin);
    if (parsed.origin !== window.location.origin) return true;
    return /\/cdn-cgi\/access\/login|\/login\b|\/signin\b/i.test(parsed.pathname);
  } catch {
    return false;
  }
}

async function safeFetch(url: string, expectJson: boolean): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(url, {
      redirect: "manual",
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new FetchFailureError("無法連線到伺服器，請確認網路狀態後重試。");
  }

  // redirect: "manual" turns 3xx responses into opaqueredirect so Access login
  // redirects never trigger a cross-origin CSP connect-src violation.
  if (response.type === "opaqueredirect" || (response.status >= 300 && response.status < 400)) {
    throw new AuthExpiredError(AUTH_EXPIRED_MESSAGE);
  }
  if (response.status === 401 || response.status === 403) {
    throw new AuthExpiredError(AUTH_EXPIRED_MESSAGE);
  }
  if (response.redirected && isLoginRedirectUrl(response.url)) {
    throw new AuthExpiredError(AUTH_EXPIRED_MESSAGE);
  }

  if (!response.ok) {
    throw new FetchFailureError(
      `載入失敗（HTTP ${response.status}），請稍後重試。`,
      response.status
    );
  }

  if (expectJson) {
    const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
    if (contentType.includes("text/html")) {
      throw new AuthExpiredError(AUTH_EXPIRED_MESSAGE);
    }
  }

  return response;
}

export async function loadIndex(force = false): Promise<IndexData> {
  if (!force && indexCache) return indexCache;
  if (!force && indexInflight) return indexInflight;

  const task = (async () => {
    const res = await safeFetch("data/index.json", true);
    let parsed: unknown;
    try {
      parsed = await res.json();
    } catch {
      throw new FetchFailureError("索引資料格式錯誤，無法解析 data/index.json。");
    }
    if (!parsed || typeof parsed !== "object" || !Array.isArray((parsed as IndexData).pages)) {
      throw new FetchFailureError("索引資料結構不正確，請重新建置網站資料。");
    }
    indexCache = parsed as IndexData;
    return indexCache;
  })();

  indexInflight = task;
  try {
    return await task;
  } finally {
    if (indexInflight === task) indexInflight = null;
  }
}

export async function loadPage(id: string): Promise<string> {
  const cached = pageCache.get(id);
  if (cached !== undefined) return cached;

  const inflight = pageInflight.get(id);
  if (inflight) return inflight;

  const task = (async () => {
    const res = await safeFetch(`data/pages/${encodeURIComponent(id)}.md`, false);
    const contentType = (res.headers.get("content-type") ?? "").toLowerCase();
    if (contentType.includes("text/html")) {
      throw new AuthExpiredError(AUTH_EXPIRED_MESSAGE);
    }
    const text = await res.text();
    pageCache.set(id, text);
    return text;
  })();

  pageInflight.set(id, task);
  try {
    return await task;
  } finally {
    if (pageInflight.get(id) === task) pageInflight.delete(id);
  }
}

export async function loadSearchNotes(): Promise<SearchData> {
  if (notesSearchCache) return notesSearchCache;
  if (notesSearchInflight) return notesSearchInflight;

  const task = (async () => {
    const res = await safeFetch("data/search-notes.json", true);
    let parsed: unknown;
    try {
      parsed = await res.json();
    } catch {
      throw new FetchFailureError("筆記搜尋索引格式錯誤。");
    }
    if (!parsed || typeof parsed !== "object" || typeof (parsed as SearchData).texts !== "object") {
      throw new FetchFailureError("筆記搜尋索引結構不正確。");
    }
    notesSearchCache = parsed as SearchData;
    return notesSearchCache;
  })();

  notesSearchInflight = task;
  try {
    return await task;
  } finally {
    if (notesSearchInflight === task) notesSearchInflight = null;
  }
}

export async function loadSearchLogs(): Promise<SearchData> {
  if (logsSearchCache) return logsSearchCache;
  if (logsSearchInflight) return logsSearchInflight;

  const task = (async () => {
    const res = await safeFetch("data/search-logs.json", true);
    let parsed: unknown;
    try {
      parsed = await res.json();
    } catch {
      throw new FetchFailureError("交接與日誌搜尋索引格式錯誤。");
    }
    if (!parsed || typeof parsed !== "object" || typeof (parsed as SearchData).texts !== "object") {
      throw new FetchFailureError("交接與日誌搜尋索引結構不正確。");
    }
    logsSearchCache = parsed as SearchData;
    return logsSearchCache;
  })();

  logsSearchInflight = task;
  try {
    return await task;
  } finally {
    if (logsSearchInflight === task) logsSearchInflight = null;
  }
}

export function resetIndexCache(): void {
  indexCache = null;
  indexInflight = null;
}

export function getLoadedSearchNotes(): SearchData | null {
  return notesSearchCache;
}

export function getLoadedSearchLogs(): SearchData | null {
  return logsSearchCache;
}
