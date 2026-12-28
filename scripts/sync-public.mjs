import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import crypto from "node:crypto";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { transform } from "esbuild";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const FRONTEND = path.join(ROOT, "frontend");
const PUBLIC = path.join(ROOT, "public");
const PUBLIC_STATIC = path.join(PUBLIC, "static");

const HTML_PAGES = [
  "index.html",
  "home.html",
  "signup.html",
  "student.html",
  "volunteer.html",
  "admin.html",
  "reset.html",
];

const FAVICON_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">' +
  '<rect width="32" height="32" rx="6" fill="#070404"/>' +
  '<path d="M8 8h16v4H12v3h10v3H12v2h12v4H8z" fill="#FF3D00"/>' +
  "</svg>";

const CLEANUP_SW = `// Cleanup service worker: clears stale caches and unregisters itself.
self.addEventListener("install", () => { self.skipWaiting(); });
self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.map((k) => caches.delete(k)));
    await self.registration.unregister();
    const clients = await self.clients.matchAll({ type: "window" });
    for (const client of clients) client.navigate(client.url).catch(() => {});
  })());
});
`;

function walkFiles(dir) {
  if (!existsSync(dir)) return [];
  const results = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...walkFiles(full));
    } else if (entry.isFile()) {
      results.push(full);
    }
  }
  return results.sort();
}

function computeStaticAssetHashes() {
  const assetHashes = new Map();
  for (const file of walkFiles(PUBLIC_STATIC)) {
    if (!/\.(css|js)$/.test(file)) continue;
    const rel = path.relative(PUBLIC_STATIC, file).replaceAll("\\", "/");
    const webPath = `/static/${rel}`;
    const digest = crypto.createHash("sha256").update(readFileSync(file)).digest("hex").slice(0, 10);
    assetHashes.set(webPath, digest);
  }
  return assetHashes;
}

function rewriteHtmlAssetRefs(html, assetHashes) {
  return html.replace(/<(?:link|script)\b[^>]*>/gi, (tag) =>
    tag.replace(
      /\b(href|src)=(["'])(\/static\/[^"'?#]+\.(?:css|js))(?:\?[^"']*)?\2/gi,
      (attrMatch, attr, quote, webPath) => {
        const fileHash = assetHashes.get(webPath);
        return fileHash ? `${attr}=${quote}${webPath}?v=${fileHash}${quote}` : attrMatch;
      }
    )
  );
}

async function build() {
  if (existsSync(PUBLIC)) {
    rmSync(PUBLIC, { recursive: true, force: true });
  }
  mkdirSync(path.join(PUBLIC_STATIC, "css"), { recursive: true });
  mkdirSync(path.join(PUBLIC_STATIC, "js"), { recursive: true });
  mkdirSync(path.join(PUBLIC_STATIC, "vendor"), { recursive: true });

  // 1. Copy existing HTML pages + favicon
  const builtPages = [];
  for (const page of HTML_PAGES) {
    const src = path.join(FRONTEND, page);
    if (!existsSync(src)) continue;
    cpSync(src, path.join(PUBLIC, page));
    builtPages.push(page);
  }
  writeFileSync(path.join(PUBLIC, "favicon.ico"), FAVICON_SVG, "utf8");

  // 2. Minify and emit every CSS file under frontend/css/** into public/static/css/**
  const cssFiles = walkFiles(path.join(FRONTEND, "css")).filter((f) => f.endsWith(".css"));
  for (const srcCss of cssFiles) {
    const rel = path.relative(path.join(FRONTEND, "css"), srcCss);
    const outCss = path.join(PUBLIC_STATIC, "css", rel);
    mkdirSync(path.dirname(outCss), { recursive: true });
    const raw = readFileSync(srcCss, "utf8");
    const min = await transform(raw, { loader: "css", minify: true });
    writeFileSync(outCss, min.code, "utf8");
  }

  // 3. Minify every JS module under frontend/js/** into public/static/js/**
  const jsFiles = walkFiles(path.join(FRONTEND, "js")).filter((f) => f.endsWith(".js"));
  for (const srcFile of jsFiles) {
    const rel = path.relative(path.join(FRONTEND, "js"), srcFile);
    const outFile = path.join(PUBLIC_STATIC, "js", rel);
    mkdirSync(path.dirname(outFile), { recursive: true });
    const raw = readFileSync(srcFile, "utf8");
    const min = await transform(raw, {
      loader: "js",
      minify: true,
      format: "esm",
      target: "es2020",
    });
    writeFileSync(outFile, min.code, "utf8");
  }

  // 4. Copy vendor bundles verbatim if present
  const vendorDir = path.join(FRONTEND, "vendor");
  if (existsSync(vendorDir)) {
    cpSync(vendorDir, path.join(PUBLIC_STATIC, "vendor"), { recursive: true });
  }

  // 5. Rewrite HTML static asset URLs with SHA-256 content hashes
  const assetHashes = computeStaticAssetHashes();
  for (const page of builtPages) {
    const htmlPath = path.join(PUBLIC, page);
    const htmlRaw = readFileSync(htmlPath, "utf8");
    writeFileSync(htmlPath, rewriteHtmlAssetRefs(htmlRaw, assetHashes), "utf8");
  }

  // 6. Emit service worker (or cleanup SW if frontend/sw.js is absent)
  const swPath = path.join(FRONTEND, "sw.js");
  if (existsSync(swPath)) {
    const hash = crypto.createHash("sha256");
    for (const file of walkFiles(PUBLIC).filter((f) => /\.(css|js|html|ico)$/.test(f))) {
      hash.update(path.relative(PUBLIC, file).replaceAll("\\", "/"));
      hash.update(readFileSync(file));
    }
    const swBuildHash = hash.digest("hex").slice(0, 12);
    const swSource = readFileSync(swPath, "utf8").replaceAll("__SW_BUILD_HASH__", swBuildHash);
    const swMin = await transform(swSource, { loader: "js", minify: true, format: "iife", target: "es2020" });
    writeFileSync(path.join(PUBLIC, "sw.js"), swMin.code, "utf8");
  } else {
    writeFileSync(path.join(PUBLIC, "sw.js"), CLEANUP_SW, "utf8");
  }

  console.log(
    `Built ${builtPages.length} pages (${builtPages.join(", ")}), ` +
      `${cssFiles.length} CSS files, ${jsFiles.length} JS modules, ` +
      `${assetHashes.size} hashed static assets`
  );
}

build().catch((err) => {
  console.error(err);
  process.exit(1);
});
