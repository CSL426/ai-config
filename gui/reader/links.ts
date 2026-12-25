import type { PageMeta } from "./types";

export interface IndexLookup {
  byId: Map<string, PageMeta>;
  bySourcePath: Map<string, PageMeta>;
  byName: Map<string, PageMeta[]>;
}

export interface ResolvedLink {
  page: PageMeta;
  heading?: string;
}

export function safeDecode(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

export function slugifyHeading(text: string): string {
  return text
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s_-]+/gu, "")
    .replace(/\s+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-|-$/g, "");
}

export function buildIndexLookup(pages: PageMeta[]): IndexLookup {
  const byId = new Map<string, PageMeta>();
  const bySourcePath = new Map<string, PageMeta>();
  const byName = new Map<string, PageMeta[]>();

  for (const page of pages) {
    byId.set(page.id, page);
    bySourcePath.set(`${page.source}\0${page.path}`, page);
    const list = byName.get(page.name);
    if (list) {
      list.push(page);
    } else {
      byName.set(page.name, [page]);
    }
  }

  return { byId, bySourcePath, byName };
}

function splitPathAndHeading(raw: string): { pathPart: string; heading?: string } {
  const hashIdx = raw.indexOf("#");
  if (hashIdx < 0) return { pathPart: raw };
  const pathPart = raw.slice(0, hashIdx);
  const rawHeading = raw.slice(hashIdx + 1);
  const decoded = safeDecode(rawHeading).trim();
  return { pathPart, heading: decoded || undefined };
}

function normalizePosixPath(baseDirParts: string[], relPath: string): string | null {
  const combined = relPath.startsWith("/")
    ? relPath.slice(1).split("/")
    : [...baseDirParts, ...relPath.split("/")];

  const resolved: string[] = [];
  for (const segment of combined) {
    if (!segment || segment === ".") continue;
    if (segment === "..") {
      if (resolved.length === 0) return null;
      resolved.pop();
    } else {
      resolved.push(segment);
    }
  }
  return resolved.length > 0 ? resolved.join("/") : null;
}

export function resolveRelativeLink(
  href: string,
  current: PageMeta,
  lookup: IndexLookup
): ResolvedLink | null {
  const { pathPart, heading } = splitPathAndHeading(href);
  const queryStripped = pathPart.split("?")[0];
  const decodedPath = safeDecode(queryStripped).trim();
  if (!decodedPath) return null;

  const baseDirParts = current.path.split("/").slice(0, -1);
  const normalized = normalizePosixPath(baseDirParts, decodedPath);
  if (!normalized) return null;

  const exact = lookup.bySourcePath.get(`${current.source}\0${normalized}`);
  if (exact) return { page: exact, heading };

  if (!normalized.toLowerCase().endsWith(".md")) {
    const withMd = lookup.bySourcePath.get(`${current.source}\0${normalized}.md`);
    if (withMd) return { page: withMd, heading };
  }

  return null;
}

export function resolveWikilink(
  rawTarget: string,
  current: PageMeta,
  lookup: IndexLookup
): ResolvedLink | null {
  const { pathPart, heading } = splitPathAndHeading(rawTarget);
  const name = pathPart.trim();
  if (!name) return null;

  let candidates = lookup.byName.get(name);
  if (!candidates && name.toLowerCase().endsWith(".md")) {
    candidates = lookup.byName.get(name.slice(0, -3));
  }
  if (!candidates || candidates.length === 0) return null;

  const sameSourceAndGroup = candidates.find(
    (p) => p.source === current.source && p.group === current.group
  );
  if (sameSourceAndGroup) return { page: sameSourceAndGroup, heading };

  const sameGroup = candidates.find((p) => p.group === current.group);
  if (sameGroup) return { page: sameGroup, heading };

  const sameSource = candidates.find((p) => p.source === current.source);
  if (sameSource) return { page: sameSource, heading };

  return { page: candidates[0], heading };
}

export function formatPageHash(id: string, heading?: string): string {
  if (heading) {
    return `#/p/${encodeURIComponent(id)}?h=${encodeURIComponent(heading)}`;
  }
  return `#/p/${encodeURIComponent(id)}`;
}
