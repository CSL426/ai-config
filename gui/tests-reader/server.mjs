import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { indexJson, pageBodies, searchLogsJson, searchNotesJson } from "./fixtures.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const assetsDir = path.resolve(__dirname, "../../ai_config/site_assets");

const SECURITY_HEADERS = {
  "Cache-Control": "private, no-store",
  "X-Robots-Tag": "noindex, nofollow",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "X-Frame-Options": "DENY",
  "Content-Security-Policy":
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; " +
    "font-src 'self'; connect-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
};

const MIME_TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".webmanifest": "application/manifest+json; charset=utf-8",
  ".jpg": "image/jpeg",
  ".webp": "image/webp",
  ".ico": "image/x-icon",
};

function send(res, status, contentType, body) {
  res.writeHead(status, { ...SECURITY_HEADERS, "Content-Type": contentType });
  res.end(body);
}

const server = http.createServer((req, res) => {
  const reqUrl = new URL(req.url ?? "/", "http://127.0.0.1:4174");
  let pathname = decodeURIComponent(reqUrl.pathname);

  // Support testing under a subpath prefix (matches site-contract.md local preview).
  if (pathname === "/preview-rand") {
    res.writeHead(302, { ...SECURITY_HEADERS, Location: "/preview-rand/" });
    res.end();
    return;
  }
  if (pathname.startsWith("/preview-rand/")) {
    pathname = pathname.slice("/preview-rand".length);
  }

  if (pathname === "/data/index.json") {
    return send(res, 200, "application/json; charset=utf-8", JSON.stringify(indexJson));
  }
  if (pathname === "/data/search-notes.json") {
    return send(res, 200, "application/json; charset=utf-8", JSON.stringify(searchNotesJson));
  }
  if (pathname === "/data/search-logs.json") {
    return send(res, 200, "application/json; charset=utf-8", JSON.stringify(searchLogsJson));
  }
  const pageMatch = pathname.match(/^\/data\/pages\/([0-9a-f]{16})\.md$/);
  if (pageMatch) {
    const body = pageBodies.get(pageMatch[1]);
    if (body === undefined) {
      return send(res, 404, "text/plain; charset=utf-8", "Not found");
    }
    return send(res, 200, "text/markdown; charset=utf-8", body);
  }

  const relative = pathname === "/" ? "index.html" : pathname.replace(/^\/+/, "");
  const resolved = path.resolve(assetsDir, relative);
  if (!resolved.startsWith(assetsDir + path.sep) && resolved !== path.join(assetsDir, "index.html")) {
    return send(res, 403, "text/plain; charset=utf-8", "Forbidden");
  }
  if (!fs.existsSync(resolved) || !fs.statSync(resolved).isFile()) {
    return send(res, 404, "text/plain; charset=utf-8", "Not found");
  }
  const ext = path.extname(resolved).toLowerCase();
  send(res, 200, MIME_TYPES[ext] ?? "application/octet-stream", fs.readFileSync(resolved));
});

const port = Number(process.env.PORT || 4174);
server.listen(port, "127.0.0.1", () => {
  console.log(`Reader test server listening on http://127.0.0.1:${port}`);
});
