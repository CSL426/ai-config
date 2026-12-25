import "./tokens.css";
import "./style.css";

import {
  getLoadedSearchLogs,
  getLoadedSearchNotes,
  loadIndex,
  loadPage,
  loadSearchLogs,
  loadSearchNotes,
  resetIndexCache,
} from "./data";
import { buildIndexLookup, formatPageHash, type IndexLookup } from "./links";
import { renderMarkdown } from "./markdown";
import {
  getSavedScrollPosition,
  parseHash,
  routeKey,
  saveScrollPosition,
  scrollToHeading,
} from "./router";
import {
  buildCorpus,
  buildHighlightedFragment,
  searchPages,
  type IndexedText,
} from "./search";
import {
  AuthExpiredError,
  FetchFailureError,
  type IndexData,
  type PageKind,
  type PageMeta,
  type RouteState,
} from "./types";

const HOME_INITIAL_LIMIT = 30;
const SEARCH_INITIAL_LIMIT = 50;
const SEARCH_DEBOUNCE_MS = 150;

const menuToggle = document.getElementById("menu-toggle") as HTMLButtonElement;
const drawerClose = document.getElementById("drawer-close") as HTMLButtonElement;
const drawerBackdrop = document.getElementById("drawer-backdrop") as HTMLElement;
const sidebarEl = document.getElementById("sidebar") as HTMLElement;
const sidebarNav = document.getElementById("sidebar-nav") as HTMLElement;
const mobileMedia = window.matchMedia("(max-width: 56rem)");
const contentEl = document.getElementById("content") as HTMLElement;
const searchInput = document.getElementById("search-input") as HTMLInputElement;
const searchClear = document.getElementById("search-clear") as HTMLButtonElement;
const searchLogsToggle = document.getElementById("search-logs-toggle") as HTMLInputElement;
const bannerEl = document.getElementById("banner") as HTMLElement;
const bannerTextEl = document.getElementById("banner-text") as HTMLElement;
const bannerActionBtn = document.getElementById("banner-action") as HTMLButtonElement;
const footerGeneratedEl = document.getElementById("footer-generated") as HTMLElement;
const footerWithheldEl = document.getElementById("footer-withheld") as HTMLElement;

let indexData: IndexData | null = null;
let lookup: IndexLookup | null = null;
const corpus = new Map<string, IndexedText>();

let currentRoute: RouteState = parseHash(window.location.hash);
let activeSidebarRoute: RouteState = currentRoute;
let searchActive = false;
let isComposing = false;
let debounceTimer: number | null = null;
let renderSeq = 0;
let searchSeq = 0;
let pendingPopState = false;
let showAllHomeNotes = false;
let searchDisplayLimit = SEARCH_INITIAL_LIMIT;
let bannerActionHandler: (() => void) | null = null;

function sourceLabel(source: string): string {
  return source === "memory" ? "共用記憶" : source;
}

function kindLabel(kind: PageKind): string {
  if (kind === "handoff") return "交接";
  if (kind === "journal") return "日誌";
  return "筆記";
}

function formatGenerated(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat("zh-Hant-TW", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(date);
  } catch {
    return iso;
  }
}

function showBanner(message: string, actionLabel: string, onAction: () => void): void {
  bannerTextEl.textContent = message;
  bannerActionBtn.textContent = actionLabel;
  bannerActionHandler = onAction;
  bannerEl.hidden = false;
}

function hideBanner(): void {
  bannerEl.hidden = true;
  bannerActionHandler = null;
}

function handleError(error: unknown, retry: () => void): void {
  if (error instanceof AuthExpiredError) {
    showBanner("登入已過期，重新整理頁面", "重新整理頁面", () => {
      window.location.reload();
    });
    return;
  }
  const message =
    error instanceof FetchFailureError
      ? error.message
      : "發生未預期的錯誤，請稍後重試。";
  showBanner(message, "重試", retry);
}

function syncSidebarInert(open: boolean): void {
  sidebarEl.inert = mobileMedia.matches && !open;
}

function setDrawerOpen(open: boolean, restoreFocus = false): void {
  document.body.classList.toggle("drawer-open", open);
  menuToggle.setAttribute("aria-expanded", String(open));
  drawerBackdrop.hidden = !open;
  syncSidebarInert(open);
  if (open) {
    drawerClose.focus();
  } else if (restoreFocus) {
    menuToggle.focus();
  }
}

function updateFooter(data: IndexData): void {
  footerGeneratedEl.textContent = "";
  footerGeneratedEl.appendChild(document.createTextNode("資料產生時間："));
  const timeEl = document.createElement("time");
  timeEl.dateTime = data.generated;
  timeEl.textContent = formatGenerated(data.generated);
  footerGeneratedEl.appendChild(timeEl);

  if (data.withheld > 0) {
    footerWithheldEl.textContent = `有 ${data.withheld} 篇因為疑似含憑證沒有放上來`;
    footerWithheldEl.hidden = false;
  } else {
    footerWithheldEl.textContent = "";
    footerWithheldEl.hidden = true;
  }
}

function createNavGroupDetails(
  groupName: string,
  items: PageMeta[],
  openByDefault: boolean,
  activeId: string | null
): HTMLDetailsElement {
  const details = document.createElement("details");
  details.className = "group-block";
  if (openByDefault || items.some((p) => p.id === activeId)) {
    details.open = true;
  }

  const summary = document.createElement("summary");
  summary.className = "group-summary";

  const nameSpan = document.createElement("span");
  nameSpan.className = "group-name";
  nameSpan.textContent = groupName;

  const countSpan = document.createElement("span");
  countSpan.className = "group-count";
  countSpan.textContent = String(items.length);

  summary.append(nameSpan, countSpan);
  details.appendChild(summary);

  const list = document.createElement("ul");
  list.className = "nav-list";

  for (const page of items) {
    const li = document.createElement("li");
    const link = document.createElement("a");
    link.className = "nav-link";
    link.href = formatPageHash(page.id);
    link.textContent = page.title;
    link.dataset.pageId = page.id;
    if (page.id === activeId) {
      link.setAttribute("aria-current", "page");
    }
    li.appendChild(link);
    list.appendChild(li);
  }

  details.appendChild(list);
  return details;
}

function renderSidebar(): void {
  if (!indexData) return;

  const activeId = activeSidebarRoute.view === "page" ? activeSidebarRoute.id : null;
  const fragment = document.createDocumentFragment();

  const homeLink = document.createElement("a");
  homeLink.className = "sidebar-home-link";
  homeLink.href = "#/";
  homeLink.textContent = "最近更新";
  if (activeSidebarRoute.view === "home" && !searchActive) {
    homeLink.setAttribute("aria-current", "page");
  }
  fragment.appendChild(homeLink);

  const noteSources = new Map<string, Map<string, PageMeta[]>>();
  const logGroups = new Map<string, PageMeta[]>();

  for (const page of indexData.pages) {
    if (page.kind === "note") {
      let groups = noteSources.get(page.source);
      if (!groups) {
        groups = new Map();
        noteSources.set(page.source, groups);
      }
      let items = groups.get(page.group);
      if (!items) {
        items = [];
        groups.set(page.group, items);
      }
      items.push(page);
    } else {
      let items = logGroups.get(page.group);
      if (!items) {
        items = [];
        logGroups.set(page.group, items);
      }
      items.push(page);
    }
  }

  for (const [source, groups] of noteSources) {
    const section = document.createElement("section");
    section.className = "source-block";
    section.setAttribute("aria-label", sourceLabel(source));

    const heading = document.createElement("h2");
    heading.className = "source-heading";
    heading.textContent = sourceLabel(source);
    section.appendChild(heading);

    for (const [groupName, items] of groups) {
      section.appendChild(createNavGroupDetails(groupName, items, true, activeId));
    }
    fragment.appendChild(section);
  }

  let logTotal = 0;
  for (const items of logGroups.values()) logTotal += items.length;

  if (logTotal > 0) {
    const logsDetails = document.createElement("details");
    logsDetails.className = "sidebar-logs";
    const activeInLogs =
      activeId !== null &&
      Array.from(logGroups.values()).some((items) => items.some((p) => p.id === activeId));
    if (activeInLogs) {
      logsDetails.open = true;
    }

    const summary = document.createElement("summary");
    summary.className = "logs-summary";
    const titleSpan = document.createElement("span");
    titleSpan.textContent = "交接與工作日誌";
    const countSpan = document.createElement("span");
    countSpan.className = "group-count";
    countSpan.textContent = String(logTotal);
    summary.append(titleSpan, countSpan);
    logsDetails.appendChild(summary);

    for (const [groupName, items] of logGroups) {
      logsDetails.appendChild(createNavGroupDetails(groupName, items, false, activeId));
    }
    fragment.appendChild(logsDetails);
  }

  sidebarNav.replaceChildren(fragment);
}

function updateSidebarActiveState(): void {
  const activeId =
    !searchActive && activeSidebarRoute.view === "page" ? activeSidebarRoute.id : null;

  const homeLink = sidebarNav.querySelector<HTMLAnchorElement>(".sidebar-home-link");
  if (homeLink) {
    if (!searchActive && activeSidebarRoute.view === "home") {
      homeLink.setAttribute("aria-current", "page");
    } else {
      homeLink.removeAttribute("aria-current");
    }
  }

  for (const link of Array.from(sidebarNav.querySelectorAll<HTMLAnchorElement>(".nav-link"))) {
    if (activeId && link.dataset.pageId === activeId) {
      link.setAttribute("aria-current", "page");
      let parent = link.parentElement;
      while (parent && parent !== sidebarNav) {
        if (parent instanceof HTMLDetailsElement) {
          parent.open = true;
        }
        parent = parent.parentElement;
      }
    } else {
      link.removeAttribute("aria-current");
    }
  }
}

function createNoteListItem(page: PageMeta, showKind = false): HTMLLIElement {
  const li = document.createElement("li");
  li.className = "note-row";

  const link = document.createElement("a");
  link.className = "note-row-link";
  link.href = formatPageHash(page.id);

  const head = document.createElement("div");
  head.className = "row-head";

  const title = document.createElement("span");
  title.className = "row-title";
  title.textContent = page.title;
  head.appendChild(title);

  if (page.updated) {
    const dateEl = document.createElement("time");
    dateEl.className = "row-date";
    dateEl.dateTime = page.updated;
    dateEl.textContent = page.updated;
    head.appendChild(dateEl);
  }

  link.appendChild(head);

  const meta = document.createElement("div");
  meta.className = "row-meta";

  const srcSpan = document.createElement("span");
  srcSpan.textContent = sourceLabel(page.source);
  meta.appendChild(srcSpan);

  const grpSpan = document.createElement("span");
  grpSpan.textContent = page.group;
  meta.appendChild(grpSpan);

  if (showKind && page.kind !== "note") {
    const badge = document.createElement("span");
    badge.className = "tag tag-kind";
    badge.textContent = kindLabel(page.kind);
    meta.appendChild(badge);
  }

  link.appendChild(meta);

  if (page.summary) {
    const summary = document.createElement("p");
    summary.className = "row-summary";
    summary.textContent = page.summary;
    link.appendChild(summary);
  }

  li.appendChild(link);
  return li;
}

function sortByRecent(pages: PageMeta[]): PageMeta[] {
  return [...pages].sort((a, b) => {
    const ua = a.updated ?? "";
    const ub = b.updated ?? "";
    if (ub !== ua) return ub.localeCompare(ua);
    return a.title.localeCompare(b.title, "zh-Hant");
  });
}

function renderHomeView(): void {
  if (!indexData) return;
  document.title = "個人筆記";

  const notes = sortByRecent(indexData.pages.filter((p) => p.kind === "note"));
  const logs = sortByRecent(indexData.pages.filter((p) => p.kind !== "note"));

  const fragment = document.createDocumentFragment();

  const heading = document.createElement("h1");
  heading.className = "page-title";
  heading.textContent = "最近更新";
  fragment.appendChild(heading);

  const subtitle = document.createElement("p");
  subtitle.className = "view-subtitle";
  subtitle.textContent =
    notes.length > 0
      ? `共 ${notes.length} 篇筆記，依更新日期由新到舊排列。`
      : "目前沒有可顯示的筆記。";
  fragment.appendChild(subtitle);

  if (notes.length > 0) {
    const list = document.createElement("ul");
    list.className = "note-list";

    const visible = showAllHomeNotes ? notes : notes.slice(0, HOME_INITIAL_LIMIT);
    for (const page of visible) {
      list.appendChild(createNoteListItem(page));
    }
    fragment.appendChild(list);

    if (!showAllHomeNotes && notes.length > HOME_INITIAL_LIMIT) {
      const moreWrap = document.createElement("div");
      moreWrap.className = "list-more";
      const moreBtn = document.createElement("button");
      moreBtn.className = "btn";
      moreBtn.type = "button";
      moreBtn.textContent = `顯示全部筆記（${notes.length} 篇）`;
      moreBtn.addEventListener("click", () => {
        showAllHomeNotes = true;
        renderHomeView();
      });
      moreWrap.appendChild(moreBtn);
      fragment.appendChild(moreWrap);
    }
  } else {
    const empty = document.createElement("div");
    empty.className = "status-box";
    const p = document.createElement("p");
    p.textContent = "尚未收錄任何一般筆記。可以從左側目錄查看其他內容。";
    empty.appendChild(p);
    fragment.appendChild(empty);
  }

  if (logs.length > 0) {
    const details = document.createElement("details");
    details.className = "home-logs";

    const summary = document.createElement("summary");
    summary.className = "home-logs-summary";
    summary.textContent = `交接與工作日誌（${logs.length} 篇）`;
    details.appendChild(summary);

    const logList = document.createElement("ul");
    logList.className = "note-list";
    for (const page of logs) {
      logList.appendChild(createNoteListItem(page, true));
    }
    details.appendChild(logList);
    fragment.appendChild(details);
  }

  contentEl.replaceChildren(fragment);
}

function renderLoadingSkeleton(): void {
  const fragment = document.createDocumentFragment();
  const titleLine = document.createElement("div");
  titleLine.className = "skeleton-line skeleton-title";
  const line1 = document.createElement("div");
  line1.className = "skeleton-line";
  const line2 = document.createElement("div");
  line2.className = "skeleton-line";
  const line3 = document.createElement("div");
  line3.className = "skeleton-line skeleton-short";
  fragment.append(titleLine, line1, line2, line3);
  contentEl.replaceChildren(fragment);
}

function renderNotFound(id: string): void {
  document.title = "找不到筆記 - 個人筆記";
  const fragment = document.createDocumentFragment();

  const heading = document.createElement("h1");
  heading.className = "page-title";
  heading.textContent = "找不到這篇筆記";

  const box = document.createElement("div");
  box.className = "status-box";
  const p = document.createElement("p");
  p.textContent = `索引中沒有識別碼為 ${id} 的頁面，可能已經被移除或沒有納入這次發佈。`;
  const backLink = document.createElement("a");
  backLink.className = "btn";
  backLink.href = "#/";
  backLink.textContent = "返回最近更新";
  box.append(p, backLink);

  fragment.append(heading, box);
  contentEl.replaceChildren(fragment);
}

async function renderPageView(
  id: string,
  headingTarget: string | undefined,
  restoreScroll: boolean
): Promise<void> {
  if (!indexData || !lookup) return;
  const seq = ++renderSeq;
  const page = lookup.byId.get(id);
  if (!page) {
    renderNotFound(id);
    if (!restoreScroll) window.scrollTo({ top: 0, behavior: "auto" });
    return;
  }

  document.title = `${page.title} - 個人筆記`;
  renderLoadingSkeleton();

  let markdown: string;
  try {
    markdown = await loadPage(page.id);
  } catch (error) {
    if (seq !== renderSeq || searchActive) return;
    handleError(error, () => {
      hideBanner();
      void renderPageView(id, headingTarget, restoreScroll);
    });
    const box = document.createElement("div");
    box.className = "status-box";
    const p = document.createElement("p");
    p.textContent =
      error instanceof AuthExpiredError
        ? "登入已過期，重新整理頁面後即可繼續閱讀。"
        : "無法載入這篇筆記內容。";
    box.appendChild(p);
    contentEl.replaceChildren(box);
    return;
  }

  if (seq !== renderSeq || searchActive) return;

  const article = document.createElement("article");

  const header = document.createElement("header");
  header.className = "article-header";

  const title = document.createElement("h1");
  title.className = "page-title";
  title.textContent = page.title;
  header.appendChild(title);

  const meta = document.createElement("div");
  meta.className = "article-meta";

  const srcTag = document.createElement("span");
  srcTag.className = "tag";
  srcTag.textContent = sourceLabel(page.source);
  meta.appendChild(srcTag);

  const groupSpan = document.createElement("span");
  groupSpan.textContent = page.group;
  meta.appendChild(groupSpan);

  if (page.kind !== "note") {
    const kindTag = document.createElement("span");
    kindTag.className = "tag tag-kind";
    kindTag.textContent = kindLabel(page.kind);
    meta.appendChild(kindTag);
  }

  if (page.updated) {
    const timeEl = document.createElement("time");
    timeEl.dateTime = page.updated;
    timeEl.textContent = `更新於 ${page.updated}`;
    meta.appendChild(timeEl);
  }

  header.appendChild(meta);

  if (page.summary) {
    const summary = document.createElement("p");
    summary.className = "article-summary";
    summary.textContent = page.summary;
    header.appendChild(summary);
  }

  const pathEl = document.createElement("p");
  pathEl.className = "article-path";
  pathEl.textContent = page.path;
  header.appendChild(pathEl);

  article.appendChild(header);

  const prose = document.createElement("div");
  prose.className = "prose";
  prose.appendChild(renderMarkdown(markdown, page, lookup));
  article.appendChild(prose);

  contentEl.replaceChildren(article);

  if (headingTarget) {
    scrollToHeading(prose, headingTarget);
  } else if (restoreScroll) {
    const saved = getSavedScrollPosition(currentRoute);
    window.scrollTo({ top: saved ?? 0, behavior: "auto" });
  } else {
    window.scrollTo({ top: 0, behavior: "auto" });
  }
}

async function runSearch(resetLimit = false): Promise<void> {
  const query = searchInput.value;
  searchClear.hidden = query.length === 0;

  if (!query.trim()) {
    if (searchActive) {
      searchActive = false;
      updateSidebarActiveState();
      await renderCurrentRoute(false);
    }
    return;
  }

  if (!indexData) return;

  searchActive = true;
  if (resetLimit) searchDisplayLimit = SEARCH_INITIAL_LIMIT;
  updateSidebarActiveState();

  const seq = ++searchSeq;
  const includeLogs = searchLogsToggle.checked;

  const needNotes = !getLoadedSearchNotes();
  const needLogs = includeLogs && !getLoadedSearchLogs();
  if (needNotes || needLogs) {
    renderLoadingSkeleton();
  }

  try {
    if (needNotes) {
      const notesData = await loadSearchNotes();
      buildCorpus(notesData.texts, corpus);
    }
    if (needLogs) {
      const logsData = await loadSearchLogs();
      buildCorpus(logsData.texts, corpus);
    }
  } catch (error) {
    if (seq !== searchSeq || !searchActive) return;
    handleError(error, () => {
      hideBanner();
      void runSearch(false);
    });
    const box = document.createElement("div");
    box.className = "status-box";
    const p = document.createElement("p");
    p.textContent =
      error instanceof AuthExpiredError
        ? "登入已過期，重新整理頁面後即可繼續搜尋。"
        : "搜尋索引載入失敗，請重試。";
    box.appendChild(p);
    contentEl.replaceChildren(box);
    return;
  }

  if (seq !== searchSeq || !searchActive) return;

  const { terms, results } = searchPages(query, indexData.pages, corpus, includeLogs);
  document.title = `搜尋：${query.trim()} - 個人筆記`;

  const fragment = document.createDocumentFragment();
  const heading = document.createElement("h1");
  heading.className = "page-title";
  heading.textContent = "搜尋結果";
  fragment.appendChild(heading);

  const subtitle = document.createElement("p");
  subtitle.className = "view-subtitle";
  subtitle.textContent = includeLogs
    ? `找到 ${results.length} 筆符合項目（包含筆記、交接與日誌）。`
    : `找到 ${results.length} 筆符合的筆記。`;
  fragment.appendChild(subtitle);

  if (results.length === 0) {
    const empty = document.createElement("div");
    empty.className = "status-box";
    const p = document.createElement("p");
    p.textContent = includeLogs
      ? "找不到符合的筆記、交接或日誌，請換個關鍵字再試一次。"
      : "找不到符合的筆記。如果要一起搜尋交接與工作日誌，請勾選上方選項。";
    const clearBtn = document.createElement("button");
    clearBtn.className = "btn";
    clearBtn.type = "button";
    clearBtn.textContent = "清除搜尋";
    clearBtn.addEventListener("click", () => {
      clearSearch();
    });
    empty.append(p, clearBtn);
    fragment.appendChild(empty);
    contentEl.replaceChildren(fragment);
    return;
  }

  const list = document.createElement("ul");
  list.className = "result-list";

  const visible = results.slice(0, searchDisplayLimit);
  for (const item of visible) {
    const li = document.createElement("li");
    li.className = "result-row";

    const link = document.createElement("a");
    link.className = "result-row-link";
    link.href = formatPageHash(item.page.id);

    const head = document.createElement("div");
    head.className = "row-head";

    const title = document.createElement("span");
    title.className = "row-title";
    title.appendChild(buildHighlightedFragment(item.page.title, terms));
    head.appendChild(title);

    if (item.page.updated) {
      const dateEl = document.createElement("time");
      dateEl.className = "row-date";
      dateEl.dateTime = item.page.updated;
      dateEl.textContent = item.page.updated;
      head.appendChild(dateEl);
    }

    link.appendChild(head);

    const meta = document.createElement("div");
    meta.className = "row-meta";
    const srcSpan = document.createElement("span");
    srcSpan.textContent = sourceLabel(item.page.source);
    meta.appendChild(srcSpan);
    const grpSpan = document.createElement("span");
    grpSpan.textContent = item.page.group;
    meta.appendChild(grpSpan);
    if (item.page.kind !== "note") {
      const badge = document.createElement("span");
      badge.className = "tag tag-kind";
      badge.textContent = kindLabel(item.page.kind);
      meta.appendChild(badge);
    }
    link.appendChild(meta);

    if (item.snippet) {
      const snippet = document.createElement("p");
      snippet.className = "result-snippet";
      snippet.appendChild(buildHighlightedFragment(item.snippet, terms));
      link.appendChild(snippet);
    }

    li.appendChild(link);
    list.appendChild(li);
  }

  fragment.appendChild(list);

  if (results.length > searchDisplayLimit) {
    const moreWrap = document.createElement("div");
    moreWrap.className = "list-more";
    const moreBtn = document.createElement("button");
    moreBtn.className = "btn";
    moreBtn.type = "button";
    moreBtn.textContent = `顯示更多結果（已顯示 ${visible.length} / ${results.length}）`;
    moreBtn.addEventListener("click", () => {
      searchDisplayLimit += SEARCH_INITIAL_LIMIT;
      void runSearch(false);
    });
    moreWrap.appendChild(moreBtn);
    fragment.appendChild(moreWrap);
  }

  contentEl.replaceChildren(fragment);
}

function scheduleSearch(): void {
  searchClear.hidden = searchInput.value.length === 0;
  if (debounceTimer !== null) {
    window.clearTimeout(debounceTimer);
  }
  debounceTimer = window.setTimeout(() => {
    debounceTimer = null;
    void runSearch(true);
  }, SEARCH_DEBOUNCE_MS);
}

function clearSearch(): void {
  if (debounceTimer !== null) {
    window.clearTimeout(debounceTimer);
    debounceTimer = null;
  }
  searchInput.value = "";
  searchClear.hidden = true;
  if (searchActive) {
    searchActive = false;
    updateSidebarActiveState();
    void renderCurrentRoute(false);
  }
}

async function renderCurrentRoute(restoreScroll: boolean): Promise<void> {
  activeSidebarRoute = currentRoute;
  updateSidebarActiveState();

  if (currentRoute.view === "home") {
    renderSeq += 1;
    renderHomeView();
    if (restoreScroll) {
      const saved = getSavedScrollPosition(currentRoute);
      window.scrollTo({ top: saved ?? 0, behavior: "auto" });
    } else {
      window.scrollTo({ top: 0, behavior: "auto" });
    }
    return;
  }

  await renderPageView(currentRoute.id, currentRoute.heading, restoreScroll);
}

async function bootstrap(): Promise<void> {
  hideBanner();
  renderLoadingSkeleton();
  try {
    const data = await loadIndex();
    indexData = data;
    lookup = buildIndexLookup(data.pages);
    updateFooter(data);
    renderSidebar();
    await renderCurrentRoute(false);
  } catch (error) {
    handleError(error, () => {
      resetIndexCache();
      void bootstrap();
    });
    footerGeneratedEl.textContent = "無法取得資料產生時間";
    const box = document.createElement("div");
    box.className = "status-box";
    const p = document.createElement("p");
    p.textContent =
      error instanceof AuthExpiredError
        ? "登入已過期，重新整理頁面後即可存取筆記。"
        : "無法載入筆記索引，請檢查上方提示後重試。";
    box.appendChild(p);
    contentEl.replaceChildren(box);
  }
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
}

function bindEvents(): void {
  menuToggle.addEventListener("click", () => {
    const isOpen = document.body.classList.contains("drawer-open");
    setDrawerOpen(!isOpen, isOpen);
  });

  drawerClose.addEventListener("click", () => {
    setDrawerOpen(false, true);
  });

  drawerBackdrop.addEventListener("click", () => {
    setDrawerOpen(false, true);
  });

  bannerActionBtn.addEventListener("click", () => {
    bannerActionHandler?.();
  });

  searchInput.addEventListener("compositionstart", () => {
    isComposing = true;
  });

  searchInput.addEventListener("compositionend", () => {
    isComposing = false;
    scheduleSearch();
  });

  searchInput.addEventListener("input", () => {
    if (!isComposing) scheduleSearch();
  });

  searchClear.addEventListener("click", () => {
    clearSearch();
    searchInput.focus();
  });

  searchLogsToggle.addEventListener("change", () => {
    if (searchInput.value.trim()) {
      void runSearch(true);
    }
  });

  // Clicking a sidebar or result link while search is active should switch back
  // to the article view even if the hash already points to that same page.
  document.addEventListener("click", (event) => {
    const target = event.target as HTMLElement | null;
    const anchor = target?.closest<HTMLAnchorElement>("a[href^='#/']");
    if (!anchor) return;

    if (document.body.classList.contains("drawer-open")) {
      setDrawerOpen(false, false);
    }

    if (searchActive) {
      const nextRoute = parseHash(anchor.getAttribute("href") ?? "");
      const nextHeading = nextRoute.view === "page" ? nextRoute.heading : undefined;
      const curHeading = currentRoute.view === "page" ? currentRoute.heading : undefined;
      if (routeKey(nextRoute) === routeKey(currentRoute) && nextHeading === curHeading) {
        searchActive = false;
        void renderCurrentRoute(false);
      }
    }
  });

  window.addEventListener("popstate", () => {
    pendingPopState = true;
  });

  window.addEventListener("hashchange", () => {
    const restoreScroll = pendingPopState;
    pendingPopState = false;
    currentRoute = parseHash(window.location.hash);
    searchActive = false;
    void renderCurrentRoute(restoreScroll);
  });

  let scrollTicking = false;
  window.addEventListener(
    "scroll",
    () => {
      if (searchActive || scrollTicking) return;
      scrollTicking = true;
      window.requestAnimationFrame(() => {
        scrollTicking = false;
        saveScrollPosition(currentRoute);
      });
    },
    { passive: true }
  );

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      if (document.body.classList.contains("drawer-open")) {
        event.preventDefault();
        setDrawerOpen(false, true);
        return;
      }
      if (document.activeElement === searchInput) {
        event.preventDefault();
        if (searchInput.value) {
          clearSearch();
        } else {
          searchInput.blur();
        }
      }
      return;
    }

    if (
      event.key === "/" &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      !isEditableTarget(event.target)
    ) {
      event.preventDefault();
      searchInput.focus();
      searchInput.select();
    }
  });
  mobileMedia.addEventListener("change", () => {
    syncSidebarInert(document.body.classList.contains("drawer-open"));
  });
  syncSidebarInert(false);
}

bindEvents();
void bootstrap();
