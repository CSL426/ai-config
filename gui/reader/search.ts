import type { PageMeta } from "./types";

export interface IndexedText {
  raw: string;
  lower: string;
}

export interface SearchResult {
  page: PageMeta;
  score: number;
  snippet: string;
}

const pageLowerCache = new WeakMap<
  PageMeta,
  { titleLower: string; summaryLower: string }
>();

function getMetaLower(page: PageMeta): { titleLower: string; summaryLower: string } {
  let cached = pageLowerCache.get(page);
  if (!cached) {
    cached = {
      titleLower: page.title.toLowerCase(),
      summaryLower: page.summary.toLowerCase(),
    };
    pageLowerCache.set(page, cached);
  }
  return cached;
}

export function buildCorpus(texts: Record<string, string>, target?: Map<string, IndexedText>): Map<string, IndexedText> {
  const map = target ?? new Map<string, IndexedText>();
  for (const [id, raw] of Object.entries(texts)) {
    if (!map.has(id)) {
      map.set(id, { raw, lower: raw.toLowerCase() });
    }
  }
  return map;
}

export function parseQueryTerms(query: string): string[] {
  const trimmed = query.trim();
  if (!trimmed) return [];
  const seen = new Set<string>();
  const terms: string[] = [];
  for (const part of trimmed.split(/\s+/u)) {
    const lower = part.toLowerCase();
    if (lower && !seen.has(lower)) {
      seen.add(lower);
      terms.push(lower);
    }
  }
  return terms;
}

export function extractSnippet(
  rawBody: string,
  lowerBody: string,
  terms: string[],
  fallbackSummary: string,
  maxLen = 150
): string {
  let firstIdx = -1;
  for (const term of terms) {
    const idx = lowerBody.indexOf(term);
    if (idx >= 0 && (firstIdx < 0 || idx < firstIdx)) {
      firstIdx = idx;
    }
  }

  if (firstIdx < 0) {
    return fallbackSummary || rawBody.slice(0, maxLen).replace(/\s+/g, " ").trim();
  }

  const lead = Math.floor(maxLen * 0.3);
  const start = Math.max(0, firstIdx - lead);
  const end = Math.min(rawBody.length, start + maxLen);
  const slice = rawBody.slice(start, end).replace(/\s+/g, " ").trim();
  const prefix = start > 0 ? "…" : "";
  const suffix = end < rawBody.length ? "…" : "";
  return `${prefix}${slice}${suffix}`;
}

export function searchPages(
  query: string,
  pages: PageMeta[],
  corpus: Map<string, IndexedText>,
  includeLogs: boolean
): { terms: string[]; results: SearchResult[] } {
  const terms = parseQueryTerms(query);
  if (terms.length === 0) return { terms: [], results: [] };

  const results: SearchResult[] = [];

  for (const page of pages) {
    if (!includeLogs && page.kind !== "note") continue;

    const { titleLower, summaryLower } = getMetaLower(page);
    const bodyEntry = corpus.get(page.id);
    const bodyLower = bodyEntry?.lower ?? "";

    let score = 0;
    let matchedAll = true;
    for (const term of terms) {
      const inTitle = titleLower.includes(term);
      const inSummary = summaryLower.includes(term);
      const inBody = bodyLower.includes(term);
      if (!inTitle && !inSummary && !inBody) {
        matchedAll = false;
        break;
      }
      if (inTitle) score += 10;
      else if (inSummary) score += 5;
      else score += 1;
    }

    if (!matchedAll) continue;

    const snippet = extractSnippet(
      bodyEntry?.raw ?? "",
      bodyLower,
      terms,
      page.summary
    );
    results.push({ page, score, snippet });
  }

  results.sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    const ua = a.page.updated ?? "";
    const ub = b.page.updated ?? "";
    if (ub !== ua) return ub.localeCompare(ua);
    return a.page.title.localeCompare(b.page.title, "zh-Hant");
  });

  return { terms, results };
}

export function buildHighlightedFragment(text: string, terms: string[]): DocumentFragment {
  const fragment = document.createDocumentFragment();
  if (!text || terms.length === 0) {
    fragment.appendChild(document.createTextNode(text));
    return fragment;
  }

  const lower = text.toLowerCase();
  const sortedTerms = [...terms].sort((a, b) => b.length - a.length);

  let cursor = 0;
  while (cursor < text.length) {
    let bestIdx = -1;
    let bestLen = 0;

    for (const term of sortedTerms) {
      const idx = lower.indexOf(term, cursor);
      if (idx >= 0 && (bestIdx < 0 || idx < bestIdx || (idx === bestIdx && term.length > bestLen))) {
        bestIdx = idx;
        bestLen = term.length;
      }
    }

    if (bestIdx < 0) {
      fragment.appendChild(document.createTextNode(text.slice(cursor)));
      break;
    }

    if (bestIdx > cursor) {
      fragment.appendChild(document.createTextNode(text.slice(cursor, bestIdx)));
    }

    const mark = document.createElement("mark");
    mark.textContent = text.slice(bestIdx, bestIdx + bestLen);
    fragment.appendChild(mark);
    cursor = bestIdx + bestLen;
  }

  return fragment;
}
