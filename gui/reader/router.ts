import { safeDecode, slugifyHeading } from "./links";
import type { RouteState } from "./types";

const scrollPositions = new Map<string, number>();

export function parseHash(hash: string): RouteState {
  const cleaned = hash.startsWith("#") ? hash.slice(1) : hash;
  if (!cleaned || cleaned === "/") {
    return { view: "home" };
  }

  const [pathPart, queryPart] = cleaned.split("?", 2);
  const match = pathPart.match(/^\/p\/([^/]+)$/);
  if (!match) {
    return { view: "home" };
  }

  const id = safeDecode(match[1]);
  let heading: string | undefined;
  if (queryPart) {
    const params = new URLSearchParams(queryPart);
    const h = params.get("h");
    if (h) heading = h;
  }
  return { view: "page", id, heading };
}

export function routeKey(route: RouteState): string {
  if (route.view === "home") return "home";
  return `page:${route.id}`;
}

export function saveScrollPosition(route: RouteState): void {
  scrollPositions.set(routeKey(route), window.scrollY);
}

export function getSavedScrollPosition(route: RouteState): number | undefined {
  return scrollPositions.get(routeKey(route));
}

export function scrollToHeading(container: HTMLElement, rawHeading: string): boolean {
  const decoded = safeDecode(rawHeading).trim();
  const slug = slugifyHeading(decoded);
  const headings = Array.from(container.querySelectorAll<HTMLElement>("h1, h2, h3, h4, h5, h6"));

  const target =
    headings.find((el) => el.id === decoded) ??
    headings.find((el) => slug && el.id === slug) ??
    headings.find((el) => (el.textContent ?? "").trim().toLowerCase() === decoded.toLowerCase());

  if (!target) return false;
  target.scrollIntoView({ behavior: "auto", block: "start" });
  return true;
}
