import DOMPurify from "dompurify";
import { Marked } from "marked";
import {
  formatPageHash,
  resolveRelativeLink,
  resolveWikilink,
  safeDecode,
  slugifyHeading,
  type IndexLookup,
} from "./links";
import type { PageMeta } from "./types";

function escapeHtmlAttr(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function escapeHtmlText(value: string): string {
  return value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

const markedInstance = new Marked({
  gfm: true,
  breaks: false,
});

markedInstance.use({
  extensions: [
    {
      name: "wikilink",
      level: "inline",
      start(src: string) {
        return src.indexOf("[[");
      },
      tokenizer(src: string) {
        const match = /^\[\[([^\[\]\n]+)\]\]/.exec(src);
        if (!match) return undefined;
        const raw = match[1].trim();
        if (!raw) return undefined;
        const pipeIdx = raw.indexOf("|");
        const target = (pipeIdx >= 0 ? raw.slice(0, pipeIdx) : raw).trim();
        const label = (pipeIdx >= 0 ? raw.slice(pipeIdx + 1) : target).trim();
        if (!target) return undefined;
        return {
          type: "wikilink",
          raw: match[0],
          target,
          label: label || target,
        };
      },
      renderer(token) {
        const { target, label } = token as unknown as { target: string; label: string };
        return `<a data-wikilink="${escapeHtmlAttr(target)}">${escapeHtmlText(label)}</a>`;
      },
    },
  ],
});

const FORBID_TAGS = [
  "script",
  "style",
  "iframe",
  "object",
  "embed",
  "form",
  "input",
  "button",
  "textarea",
  "select",
  "base",
  "meta",
  "link",
  "svg",
  "math",
  "picture",
  "source",
  "video",
  "audio",
];

const FORBID_ATTR = ["style", "srcdoc", "formaction"];

const SAFE_DATA_IMAGE_RE = /^data:image\/(?:png|jpeg|jpg|gif|webp);base64,[a-z0-9+/=]+$/i;
const EXTERNAL_URL_RE = /^(?:https?:\/\/|\/\/)/i;

function makeExternalLink(
  ownerDoc: Document,
  url: string,
  label: string,
  className?: string
): HTMLAnchorElement {
  const link = ownerDoc.createElement("a");
  link.href = url.startsWith("//") ? `https:${url}` : url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  if (className) link.className = className;
  link.textContent = label;
  return link;
}

function makeUnresolvedSpan(
  ownerDoc: Document,
  text: string,
  className: string
): HTMLSpanElement {
  const span = ownerDoc.createElement("span");
  span.className = className;
  span.textContent = text;
  return span;
}

// Chromium evaluates inline `style` attributes during DOMParser.parseFromString
// inside DOMPurify before FORBID_ATTR removes them, emitting a spurious
// `style-src-attr` CSP violation. Code blocks are already `&lt;`-escaped by marked.
function stripInlineStyleAttrs(html: string): string {
  return html.replace(/<[^>]+>/g, (tag) =>
    tag.replace(/\s+style\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+)/gi, "")
  );
}

export function renderMarkdown(
  rawMarkdown: string,
  currentPage: PageMeta,
  lookup: IndexLookup
): DocumentFragment {
  const html = markedInstance.parse(rawMarkdown) as string;
  // Sanitize to a string first and rewrite all nodes inside the inert DOMParser
  // document before adopting them into the live document. This keeps forbidden
  // `style` attributes and external `<img>` URLs from triggering CSP reports
  // or browser image prefetches when entering the live document.
  const cleanHtml = DOMPurify.sanitize(stripInlineStyleAttrs(html), {
    FORBID_TAGS,
    FORBID_ATTR,
    ADD_ATTR: ["data-wikilink"],
  });
  const parsed = new DOMParser().parseFromString(cleanHtml, "text/html");
  const root = parsed.body;

  // site_build.py keeps the leading `# Title` inside the Markdown file while
  // the article header renders `page.title`, so drop the duplicate heading.
  const firstChild = root.firstElementChild;
  if (
    firstChild &&
    firstChild.tagName === "H1" &&
    (firstChild.textContent ?? "").trim() === currentPage.title.trim()
  ) {
    firstChild.remove();
  }

  const usedHeadingIds = new Map<string, number>();
  for (const heading of Array.from(root.querySelectorAll("h1, h2, h3, h4, h5, h6"))) {
    const rawText = (heading.textContent ?? "").trim();
    const base = slugifyHeading(rawText) || "section";
    const count = usedHeadingIds.get(base) ?? 0;
    usedHeadingIds.set(base, count + 1);
    heading.id = count === 0 ? base : `${base}-${count}`;
  }

  for (const table of Array.from(root.querySelectorAll("table"))) {
    const wrapper = parsed.createElement("div");
    wrapper.className = "table-wrap";
    table.parentNode?.insertBefore(wrapper, table);
    wrapper.appendChild(table);
  }

  for (const img of Array.from(root.querySelectorAll("img"))) {
    const src = (img.getAttribute("src") ?? "").trim();
    const alt = (img.getAttribute("alt") ?? "").trim();
    if (SAFE_DATA_IMAGE_RE.test(src)) {
      img.className = "prose-img";
      img.setAttribute("loading", "lazy");
      img.setAttribute("decoding", "async");
      continue;
    }
    if (EXTERNAL_URL_RE.test(src)) {
      const label = alt ? `圖片連結：${alt}` : `圖片連結：${src}`;
      img.replaceWith(makeExternalLink(parsed, src, label, "ext-img-link"));
      continue;
    }
    const label = alt ? `[圖片：${alt}]` : "[未載入圖片]";
    img.replaceWith(makeUnresolvedSpan(parsed, label, "unresolved-img"));
  }

  for (const anchor of Array.from(root.querySelectorAll("a"))) {
    const text = anchor.textContent ?? "";
    const wikilinkTarget = anchor.getAttribute("data-wikilink");
    if (wikilinkTarget !== null) {
      anchor.removeAttribute("data-wikilink");
      const resolved = resolveWikilink(wikilinkTarget, currentPage, lookup);
      if (resolved) {
        anchor.href = formatPageHash(resolved.page.id, resolved.heading);
        anchor.removeAttribute("target");
        anchor.removeAttribute("rel");
      } else {
        anchor.replaceWith(makeUnresolvedSpan(parsed, text || wikilinkTarget, "unresolved-link"));
      }
      continue;
    }

    const href = (anchor.getAttribute("href") ?? "").trim();
    if (!href) {
      anchor.replaceWith(makeUnresolvedSpan(parsed, text, "unresolved-link"));
      continue;
    }

    if (EXTERNAL_URL_RE.test(href)) {
      anchor.href = href.startsWith("//") ? `https:${href}` : href;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      continue;
    }

    if (/^mailto:/i.test(href)) {
      continue;
    }

    if (href.startsWith("#/p/")) {
      continue;
    }

    if (href.startsWith("#")) {
      const heading = safeDecode(href.slice(1)).trim();
      anchor.href = formatPageHash(currentPage.id, heading || undefined);
      continue;
    }

    // Reject any remaining explicit URI scheme (e.g. javascript:, data:, vbscript:).
    if (/^[a-z][a-z0-9+.-]*:/i.test(href)) {
      anchor.replaceWith(makeUnresolvedSpan(parsed, text, "unresolved-link"));
      continue;
    }

    const resolved = resolveRelativeLink(href, currentPage, lookup);
    if (resolved) {
      anchor.href = formatPageHash(resolved.page.id, resolved.heading);
    } else {
      anchor.replaceWith(makeUnresolvedSpan(parsed, text || href, "unresolved-link"));
    }
  }

  const fragment = document.createDocumentFragment();
  while (root.firstChild) {
    fragment.appendChild(document.adoptNode(root.firstChild));
  }
  return fragment;
}
