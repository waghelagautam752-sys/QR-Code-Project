import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import crypto from "node:crypto";
import path from "node:path";
import { fileURLToPath } from "node:url";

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

const RELATIVE_JS_IMPORT_PATTERNS = [
  /(\bfrom\s*)(["'])(\.\.?\/[^"'?#]+\.js)(?:\?[^"']*)?\2/g,
  /(\bimport\s*)(["'])(\.\.?\/[^"'?#]+\.js)(?:\?[^"']*)?\2/g,
  /(\bimport\s*\(\s*)(["'])(\.\.?\/[^"'?#]+\.js)(?:\?[^"']*)?\2/g,
];

function sha256Short(data) {
  return crypto.createHash("sha256").update(data).digest("hex").slice(0, 10);
}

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

function extractRelativeJsImports(code, importerFile, jsFileSet) {
  const deps = [];
  for (const pattern of RELATIVE_JS_IMPORT_PATTERNS) {
    pattern.lastIndex = 0;
    let match;
    while ((match = pattern.exec(code)) !== null) {
      const resolved = path.resolve(path.dirname(importerFile), match[3]);
      if (jsFileSet.has(resolved)) {
        deps.push(resolved);
      }
    }
  }
  return deps;
}

function rewriteRelativeJsImports(code, importerFile, jsHashes) {
  let rewritten = code;
  for (const pattern of RELATIVE_JS_IMPORT_PATTERNS) {
    rewritten = rewritten.replace(pattern, (fullMatch, prefix, quote, relSpecifier) => {
      const resolved = path.resolve(path.dirname(importerFile), relSpecifier);
      const depHash = jsHashes.get(resolved);
      return depHash ? `${prefix}${quote}${relSpecifier}?v=${depHash}${quote}` : fullMatch;
    });
  }
  return rewritten;
}

function rewritePublicJsImports() {
  const jsDir = path.join(PUBLIC_STATIC, "js");
  const publicJsFiles = walkFiles(jsDir).filter((f) => f.endsWith(".js"));
  const jsFileSet = new Set(publicJsFiles);
  const jsHashes = new Map();
  const visiting = new Set();

  function visit(file) {
    if (jsHashes.has(file)) return;
    const raw = readFileSync(file, "utf8");
    if (visiting.has(file)) {
      jsHashes.set(file, sha256Short(raw));
      return;
    }
    visiting.add(file);
    for (const dep of extractRelativeJsImports(raw, file, jsFileSet)) {
      visit(dep);
    }
    visiting.delete(file);

    const rewritten = rewriteRelativeJsImports(raw, file, jsHashes);
    if (rewritten !== raw) {
      writeFileSync(file, rewritten, "utf8");
    }
    jsHashes.set(file, sha256Short(rewritten));
  }

  for (const file of publicJsFiles) {
    visit(file);
  }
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

function build() {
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

  // 2. Copy all CSS files under frontend/css/** into public/static/css/**
  const cssFiles = walkFiles(path.join(FRONTEND, "css")).filter((f) => f.endsWith(".css"));
  for (const srcCss of cssFiles) {
    const rel = path.relative(path.join(FRONTEND, "css"), srcCss);
    const outCss = path.join(PUBLIC_STATIC, "css", rel);
    mkdirSync(path.dirname(outCss), { recursive: true });
    cpSync(srcCss, outCss);
  }

  // 3. Copy all JS modules under frontend/js/** into public/static/js/**
  const jsFiles = walkFiles(path.join(FRONTEND, "js")).filter((f) => f.endsWith(".js"));
  for (const srcFile of jsFiles) {
    const rel = path.relative(path.join(FRONTEND, "js"), srcFile);
    const outFile = path.join(PUBLIC_STATIC, "js", rel);
    mkdirSync(path.dirname(outFile), { recursive: true });
    cpSync(srcFile, outFile);
  }

  // 4. Copy vendor bundles verbatim if present
  const vendorDir = path.join(FRONTEND, "vendor");
  if (existsSync(vendorDir)) {
    cpSync(vendorDir, path.join(PUBLIC_STATIC, "vendor"), { recursive: true });
  }

  // 5. Rewrite relative JS imports topologically, then rewrite HTML static asset URLs
  rewritePublicJsImports();
  const assetHashes = computeStaticAssetHashes();
  for (const page of builtPages) {
    const htmlPath = path.join(PUBLIC, page);
    const htmlRaw = readFileSync(htmlPath, "utf8");
    writeFileSync(htmlPath, rewriteHtmlAssetRefs(htmlRaw, assetHashes), "utf8");
  }

  // 6. Emit service worker (or cleanup SW if frontend/sw.js is absent)
  const swPath = path.join(FRONTEND, "sw.js");
  if (existsSync(swPath)) {
    cpSync(swPath, path.join(PUBLIC, "sw.js"));
  } else {
    writeFileSync(path.join(PUBLIC, "sw.js"), CLEANUP_SW, "utf8");
  }

  console.log(
    `Built ${builtPages.length} pages (${builtPages.join(", ")}), ` +
      `${cssFiles.length} CSS files, ${jsFiles.length} JS modules, ` +
      `${assetHashes.size} hashed static assets`
  );
}

build();
