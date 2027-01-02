import { mkdir, readFile, stat, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, "..");
const outDir = path.join(rootDir, "frontend", "vendor");

const bundles = [
  {
    pkg: "three",
    outfile: "three.esm.min.js",
    contents: 'export * from "three";\n',
  },
  {
    pkg: "gsap",
    outfile: "gsap.esm.min.js",
    contents: [
      'import { gsap } from "gsap";',
      'import { ScrollTrigger } from "gsap/ScrollTrigger";',
      "gsap.registerPlugin(ScrollTrigger);",
      "export { gsap, ScrollTrigger };",
      "export default gsap;",
      "",
    ].join("\n"),
  },
  {
    pkg: "lenis",
    outfile: "lenis.esm.min.js",
    contents: [
      'import Lenis from "lenis";',
      "export { Lenis };",
      "export default Lenis;",
      "",
    ].join("\n"),
  },
];

async function readPackageVersion(pkgName) {
  const pkgJsonPath = path.join(rootDir, "node_modules", pkgName, "package.json");
  const pkgJson = JSON.parse(await readFile(pkgJsonPath, "utf8"));
  return pkgJson.version;
}

await mkdir(outDir, { recursive: true });

const manifestBundles = {};

for (const entry of bundles) {
  const outPath = path.join(outDir, entry.outfile);
  await build({
    stdin: {
      contents: entry.contents,
      resolveDir: rootDir,
      sourcefile: `${entry.pkg}-entry.js`,
      loader: "js",
    },
    bundle: true,
    format: "esm",
    platform: "browser",
    minify: true,
    target: "es2020",
    outfile: outPath,
    logLevel: "warning",
  });

  const fileStat = await stat(outPath);
  const version = await readPackageVersion(entry.pkg);

  manifestBundles[entry.outfile] = {
    package: entry.pkg,
    version,
    bytes: fileStat.size,
  };
}

const manifest = {
  generatedBy: "scripts/build-vendor.mjs",
  format: "esm",
  target: "es2020",
  bundles: manifestBundles,
};

await writeFile(
  path.join(outDir, "vendor-manifest.json"),
  `${JSON.stringify(manifest, null, 2)}\n`,
  "utf8"
);

console.log("Built vendor bundles:");
for (const [file, info] of Object.entries(manifestBundles)) {
  console.log(`  ${file}: ${info.package}@${info.version} (${info.bytes} bytes)`);
}
