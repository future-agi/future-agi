import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ALL_EXTS = [
  "",
  ".js",
  ".jsx",
  ".ts",
  ".tsx",
  ".mjs",
  ".cjs",
  ".json",
  ".css",
  ".scss",
];
const CODE_EXTS = [".js", ".jsx", ".ts", ".tsx", ".mjs"];
const INDEX_FILES = ["index.js", "index.jsx", "index.ts", "index.tsx"];

function isTestOrStoryPath(filePath) {
  return /(?:^|\/)(?:__tests__|__mocks__)(?:\/|$)|\.(?:test|spec|stories)\.[cm]?[jt]sx?$/.test(
    filePath.replaceAll("\\", "/"),
  );
}

/**
 * Strip JS/TS single-line and block comments while preserving string literals
 * and newlines so commented-out imports never trigger false positives.
 */
export function stripComments(source) {
  let out = "";
  let i = 0;
  const len = source.length;
  while (i < len) {
    const ch = source[i];
    const next = source[i + 1];
    if (ch === '"' || ch === "'" || ch === "`") {
      const quote = ch;
      out += ch;
      i += 1;
      while (i < len) {
        const c = source[i];
        out += c;
        if (c === "\\" && i + 1 < len) {
          out += source[i + 1];
          i += 2;
          continue;
        }
        i += 1;
        if (c === quote) break;
      }
      continue;
    }
    if (ch === "/" && next === "/") {
      i += 2;
      while (i < len && source[i] !== "\n") i += 1;
      continue;
    }
    if (ch === "/" && next === "*") {
      i += 2;
      while (i < len && !(source[i] === "*" && source[i + 1] === "/")) {
        if (source[i] === "\n") out += "\n";
        i += 1;
      }
      i += 2;
      continue;
    }
    out += ch;
    i += 1;
  }
  return out;
}

function isFile(filePath) {
  try {
    return fs.statSync(filePath).isFile();
  } catch {
    return false;
  }
}

export function resolveModule(fromFile, specifier, srcRoot, exts = ALL_EXTS) {
  const cleanSpec = specifier.split("?")[0].split("#")[0];
  let base;
  if (cleanSpec.startsWith("./") || cleanSpec.startsWith("../")) {
    base = path.resolve(path.dirname(fromFile), cleanSpec);
  } else if (cleanSpec.startsWith("src/")) {
    base = path.resolve(srcRoot, cleanSpec.slice(4));
  } else {
    return null;
  }
  for (const ext of exts) {
    if (isFile(base + ext)) return base + ext;
  }
  for (const idx of INDEX_FILES) {
    const candidate = path.join(base, idx);
    if (isFile(candidate)) return candidate;
  }
  return null;
}

function collectExports(filePath, srcRoot, cache, seen = new Set()) {
  if (cache.has(filePath)) return cache.get(filePath);
  if (seen.has(filePath)) return { names: new Set(), hasStarUnknown: false };
  seen.add(filePath);

  const raw = fs.readFileSync(filePath, "utf8");
  const stripped = stripComments(raw);
  const names = new Set();
  let hasStarUnknown = false;

  for (const m of stripped.matchAll(
    /\bexport\s+(?:declare\s+)?(?:async\s+)?(?:const|let|var|function\*?|class|type|interface|enum)\s+([A-Za-z_$][\w$]*)/g,
  )) {
    names.add(m[1]);
  }
  for (const m of stripped.matchAll(
    /\bexport\s+(?:const|let|var)\s*\{([^}]*)\}/g,
  )) {
    for (const part of m[1].split(",")) {
      const alias = part.split("=")[0].trim().split(":").pop().trim();
      if (alias && /^[A-Za-z_$][\w$]*$/.test(alias)) names.add(alias);
    }
  }
  for (const m of stripped.matchAll(/\bexport\s+(?:type\s+)?\{([^}]*)\}/g)) {
    for (const part of m[1].split(",")) {
      const cleaned = part.trim().replace(/^type\s+/, "");
      if (!cleaned) continue;
      const exported = cleaned.split(/\s+as\s+/).pop().trim();
      if (exported) names.add(exported);
    }
  }
  for (const m of stripped.matchAll(
    /\bexport\s+\*\s+as\s+([A-Za-z_$][\w$]*)\s+from\s+["']([^"']+)["']/g,
  )) {
    names.add(m[1]);
  }
  for (const m of stripped.matchAll(
    /\bexport\s+\*\s+from\s+["']([^"']+)["']/g,
  )) {
    const target = resolveModule(filePath, m[1], srcRoot, ["", ...CODE_EXTS]);
    if (target && CODE_EXTS.includes(path.extname(target))) {
      const nested = collectExports(target, srcRoot, cache, seen);
      for (const n of nested.names) names.add(n);
      if (nested.hasStarUnknown) hasStarUnknown = true;
    } else {
      hasStarUnknown = true;
    }
  }

  const result = { names, hasStarUnknown };
  cache.set(filePath, result);
  return result;
}

function walkFiles(dir, out = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === "node_modules" || entry.name === "dist") continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      walkFiles(full, out);
    } else if (CODE_EXTS.includes(path.extname(entry.name))) {
      out.push(full);
    }
  }
  return out;
}

function extractRelativeSpecifiers(strippedSource) {
  const specs = [];
  const patterns = [
    /(?:^|[;\n])\s*(?:import|export)\s+(?:type\s+)?(?:[^"';\n]*?\s+from\s+)?["'](\.{1,2}\/[^"']+|src\/[^"']+)["']/g,
    /\bimport\s*\(\s*["'](\.{1,2}\/[^"']+|src\/[^"']+)["']\s*\)/g,
  ];
  for (const re of patterns) {
    for (const m of strippedSource.matchAll(re)) {
      specs.push(m[1]);
    }
  }
  return specs;
}

/**
 * Verify frontend import & export integrity:
 * 1. Every named import from a relative or src/ code module across all non-test
 *    files under srcRoot must be exported by its target module.
 * 2. Every relative or src/ import reachable from the app entry point
 *    (src/main.jsx or src/main.tsx) must resolve to an existing file.
 */
export function checkFrontendImports(srcRoot, { entryFile = null } = {}) {
  const absRoot = path.resolve(srcRoot);
  const allFiles = walkFiles(absRoot).filter(
    (file) => !isTestOrStoryPath(path.relative(absRoot, file)),
  );
  const exportCache = new Map();
  const missingExports = [];
  const unresolvedImports = [];

  for (const file of allFiles) {
    const raw = fs.readFileSync(file, "utf8");
    const stripped = stripComments(raw);
    const namedImportRe =
      /\bimport\s+(?:[A-Za-z_$][\w$]*\s*,\s*)?\{([^}]*)\}\s*from\s*["'](\.{1,2}\/[^"']+|src\/[^"']+)["']/g;
    for (const m of stripped.matchAll(namedImportRe)) {
      const target = resolveModule(file, m[2], absRoot, ["", ...CODE_EXTS]);
      if (!target || !CODE_EXTS.includes(path.extname(target))) continue;
      const exportsInfo = collectExports(target, absRoot, exportCache);
      if (exportsInfo.hasStarUnknown) continue;
      for (const item of m[1].split(",")) {
        const trimmed = item.trim();
        if (!trimmed || /^type\s+/.test(trimmed)) continue;
        const importedName = trimmed.split(/\s+as\s+/)[0].trim();
        if (
          importedName &&
          importedName !== "default" &&
          !exportsInfo.names.has(importedName)
        ) {
          missingExports.push(
            `${path.relative(absRoot, file)} imports { ${importedName} } from ${path.relative(absRoot, target)}`,
          );
        }
      }
    }
  }

  const resolvedEntry =
    entryFile ||
    resolveModule(path.join(absRoot, "__entry__"), "./main", absRoot, [
      "",
      ...CODE_EXTS,
    ]);
  if (resolvedEntry && isFile(resolvedEntry)) {
    const visited = new Set();
    const queue = [resolvedEntry];
    while (queue.length > 0) {
      const current = queue.shift();
      if (visited.has(current)) continue;
      visited.add(current);
      if (!CODE_EXTS.includes(path.extname(current))) continue;
      const stripped = stripComments(fs.readFileSync(current, "utf8"));
      for (const spec of extractRelativeSpecifiers(stripped)) {
        const target = resolveModule(current, spec, absRoot, ALL_EXTS);
        if (!target) {
          unresolvedImports.push(
            `${path.relative(absRoot, current)} cannot resolve "${spec}"`,
          );
        } else if (!visited.has(target)) {
          queue.push(target);
        }
      }
    }
  }

  return { missingExports, unresolvedImports };
}

const isMain =
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isMain) {
  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const defaultSrcRoot = path.resolve(scriptDir, "../src");
  const srcRoot = process.argv[2] ? path.resolve(process.argv[2]) : defaultSrcRoot;
  const { missingExports, unresolvedImports } = checkFrontendImports(srcRoot);
  if (missingExports.length > 0 || unresolvedImports.length > 0) {
    console.error("Frontend import/export integrity check failed:");
    for (const err of unresolvedImports) {
      console.error(`  [unresolved-import] ${err}`);
    }
    for (const err of missingExports) {
      console.error(`  [missing-export] ${err}`);
    }
    process.exit(1);
  }
  console.log("Frontend import/export integrity check passed (0 unresolved reachable imports, 0 missing named exports).");
}
