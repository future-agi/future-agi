/* eslint-env node */
/* eslint-disable no-console */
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

export const DEFAULT_DIST_TEST_FIXTURE_MARKERS = Object.freeze([
  "src/test-fixtures/",
  "gpt-6-luna-2026-09",
  "call_1b_000003_1",
  "call_1a_000003_1",
  "cm_alice_mbp14",
  "that ran some seeded runs; shown on those runs only.",
  "Use the acme-support-sandbox tools to look up orders, customers, refunds and tickets.",
  "Our whole team is locked out since this morning's SSO change.",
]);

// Folders of the API layer that must not import from the UI built on it.
const ONE_WAY_API_FOLDERS = [
  "api/simulate-environments/",
  "api/rl-training/",
  "api/agents/",
  "api/agent-definition/",
];
const UI_FOLDERS = ["sections/", "pages/", "components/"];

function isTestOrStoryPath(filePath) {
  return /(?:^|\/)(?:__tests__|__mocks__)(?:\/|$)|\.(?:test|spec|stories)\.[cm]?[jt]sx?$/.test(
    filePath.replaceAll("\\", "/"),
  );
}

function isTestFilePath(filePath) {
  return /\.(?:test|spec)\.[cm]?[jt]sx?$/.test(filePath.replaceAll("\\", "/"));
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

function extractStaticSpecifiers(strippedSource) {
  const specs = [];
  const staticRe =
    /(?:^|[;\n])\s*(?:import|export)\s+(?:type\s+)?(?:[^"';]*?\s+from\s+)?["'](\.{1,2}\/[^"']+|src\/[^"']+)["']/g;
  for (const m of strippedSource.matchAll(staticRe)) {
    specs.push(m[1]);
  }
  return specs;
}

function extractRelativeSpecifiers(strippedSource) {
  const specs = extractStaticSpecifiers(strippedSource);
  const dynamicRe = /\bimport\s*\(\s*["'](\.{1,2}\/[^"']+|src\/[^"']+)["']\s*\)/g;
  for (const m of strippedSource.matchAll(dynamicRe)) {
    specs.push(m[1]);
  }
  return specs;
}

function extractMockSpecifiers(strippedSource) {
  const specs = [];
  const mockRe =
    /\bvi\.(?:mock|doMock|importActual)\s*\(\s*["'](\.{1,2}\/[^"']+|src\/[^"']+)["']/g;
  for (const m of strippedSource.matchAll(mockRe)) {
    specs.push(m[1]);
  }
  return specs;
}

function targetsTestFixtures(fromFile, specifier, srcRoot) {
  const resolved = resolveModule(fromFile, specifier, srcRoot, ALL_EXTS);
  if (resolved) {
    const rel = path.relative(srcRoot, resolved).replaceAll("\\", "/");
    return rel === "test-fixtures" || rel.startsWith("test-fixtures/") || /(?:^|\/)test-fixtures(?:\/|$)/.test(rel);
  }
  return /(?:^|\/)test-fixtures(?:\/|$)/.test(specifier);
}

function targetsUiFolder(fromFile, specifier, srcRoot) {
  const target = specifier.startsWith("src/")
    ? specifier.slice(4)
    : path
        .relative(srcRoot, path.resolve(path.dirname(fromFile), specifier))
        .replaceAll("\\", "/");
  return UI_FOLDERS.some((folder) => `${target}/`.startsWith(folder));
}

export function loadMockBaseline(baselinePath) {
  if (!baselinePath || !isFile(baselinePath)) return new Set();
  const parsed = JSON.parse(fs.readFileSync(baselinePath, "utf8"));
  if (!Array.isArray(parsed)) {
    throw new Error(`Invalid test mock baseline JSON in ${baselinePath}`);
  }
  return new Set(parsed);
}

/**
 * Verify frontend import & export integrity:
 * 1. Every named import from a relative or src/ code module across all non-test
 *    files under srcRoot must be exported by its target module.
 * 2. Every relative or src/ import reachable from the app entry point
 *    (src/main.jsx or src/main.tsx) must resolve to an existing file.
 * 3. No non-test source module may statically import from test-fixtures/
 *    (preview fixtures must be lazily imported behind an environment guard).
 * 4. Every relative or src/ static import in test files must resolve, and any
 *    unresolved vi.mock/vi.doMock/vi.importActual specifier not in mockBaseline fails.
 * 5. No non-test module under ONE_WAY_API_FOLDERS may import, statically or
 *    dynamically, from src/sections, src/pages or src/components.
 */
export function checkFrontendImports(
  srcRoot,
  { entryFile = null, mockBaseline = new Set() } = {},
) {
  const absRoot = path.resolve(srcRoot);
  const allCodeFiles = walkFiles(absRoot);
  const prodFiles = allCodeFiles.filter(
    (file) => !isTestOrStoryPath(path.relative(absRoot, file)),
  );
  const testFiles = allCodeFiles.filter((file) =>
    isTestFilePath(path.relative(absRoot, file)),
  );

  const exportCache = new Map();
  const missingExports = [];
  const unresolvedImports = [];
  const staticTestFixtureImports = [];
  const upwardApiImports = [];
  const unresolvedTestImports = [];
  const allUnresolvedTestMocks = [];

  for (const file of prodFiles) {
    const relFile = path.relative(absRoot, file).replaceAll("\\", "/");
    const raw = fs.readFileSync(file, "utf8");
    const stripped = stripComments(raw);

    // A fixture module importing another fixture is reached only through a
    // prod import of the first one, which this loop already reports.
    const isFixtureModule = /(?:^|\/)test-fixtures\//.test(relFile);
    for (const spec of extractStaticSpecifiers(stripped)) {
      if (!isFixtureModule && targetsTestFixtures(file, spec, absRoot)) {
        staticTestFixtureImports.push(
          `${relFile} statically imports test-fixtures module "${spec}"`,
        );
      }
    }

    if (ONE_WAY_API_FOLDERS.some((folder) => relFile.startsWith(folder))) {
      for (const spec of extractRelativeSpecifiers(stripped)) {
        if (targetsUiFolder(file, spec, absRoot)) {
          upwardApiImports.push(`${relFile} imports "${spec}"`);
        }
      }
    }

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
            `${relFile} imports { ${importedName} } from ${path.relative(absRoot, target).replaceAll("\\", "/")}`,
          );
        }
      }
    }
  }

  for (const file of testFiles) {
    const relFile = path.relative(absRoot, file).replaceAll("\\", "/");
    const stripped = stripComments(fs.readFileSync(file, "utf8"));
    for (const spec of extractStaticSpecifiers(stripped)) {
      if (!resolveModule(file, spec, absRoot, ALL_EXTS)) {
        unresolvedTestImports.push(`${relFile} cannot resolve "${spec}"`);
      }
    }
    for (const spec of extractMockSpecifiers(stripped)) {
      if (!resolveModule(file, spec, absRoot, ALL_EXTS)) {
        allUnresolvedTestMocks.push(`${relFile} -> ${spec}`);
      }
    }
  }

  const baselineSet =
    mockBaseline instanceof Set ? mockBaseline : new Set(mockBaseline || []);
  const unresolvedTestMocks = allUnresolvedTestMocks.filter(
    (entry) => !baselineSet.has(entry),
  );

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
            `${path.relative(absRoot, current).replaceAll("\\", "/")} cannot resolve "${spec}"`,
          );
        } else if (!visited.has(target)) {
          queue.push(target);
        }
      }
    }
  }

  return {
    missingExports,
    unresolvedImports,
    staticTestFixtureImports,
    upwardApiImports,
    unresolvedTestImports,
    unresolvedTestMocks,
    allUnresolvedTestMocks,
  };
}

function walkDistJs(dir, out = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      walkDistJs(full, out);
    } else if (entry.name.endsWith(".js") || entry.name.endsWith(".mjs")) {
      out.push(full);
    }
  }
  return out;
}

/**
 * Scan built JS bundle assets under distDir to ensure test-fixtures modules
 * were excluded from production builds.
 */
export function checkDistBundle(
  distDir,
  { markers = DEFAULT_DIST_TEST_FIXTURE_MARKERS } = {},
) {
  const absDist = path.resolve(distDir);
  const assetsDir = path.join(absDist, "assets");
  if (!fs.existsSync(assetsDir)) {
    throw new Error(`Built assets directory not found: ${assetsDir}`);
  }
  const leaks = [];
  for (const jsFile of walkDistJs(assetsDir)) {
    const content = fs.readFileSync(jsFile, "utf8");
    const rel = path.relative(absDist, jsFile).replaceAll("\\", "/");
    for (const marker of markers) {
      if (content.includes(marker)) {
        leaks.push(`${rel} contains test-fixture marker "${marker}"`);
      }
    }
  }
  return { leaks };
}

const isMain =
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isMain) {
  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const args = process.argv.slice(2);
  const distIdx = args.indexOf("--dist");
  if (distIdx >= 0) {
    const distArg = args[distIdx + 1];
    if (!distArg) {
      console.error("Missing path argument for --dist");
      process.exit(2);
    }
    const { leaks } = checkDistBundle(distArg);
    if (leaks.length > 0) {
      console.error("Production bundle test-fixture check failed:");
      for (const leak of leaks) {
        console.error(`  [dist-fixture-leak] ${leak}`);
      }
      process.exit(1);
    }
    console.log("Production bundle test-fixture check passed (0 leaks).");
    process.exit(0);
  }

  const defaultSrcRoot = path.resolve(scriptDir, "../src");
  const defaultBaseline = path.join(scriptDir, "frontend-test-mock-baseline.json");
  const srcRoot = args[0] ? path.resolve(args[0]) : defaultSrcRoot;
  const mockBaseline =
    !args[0] && isFile(defaultBaseline) ? loadMockBaseline(defaultBaseline) : new Set();

  const {
    missingExports,
    unresolvedImports,
    staticTestFixtureImports,
    upwardApiImports,
    unresolvedTestImports,
    unresolvedTestMocks,
  } = checkFrontendImports(srcRoot, { mockBaseline });

  const errors = [
    ...unresolvedImports.map((e) => `[unresolved-import] ${e}`),
    ...missingExports.map((e) => `[missing-export] ${e}`),
    ...staticTestFixtureImports.map((e) => `[static-test-fixture] ${e}`),
    ...upwardApiImports.map(
      (e) =>
        `[api-imports-ui] ${e}: move what it needs into src/api or src/utils`,
    ),
    ...unresolvedTestImports.map((e) => `[unresolved-test-import] ${e}`),
    ...unresolvedTestMocks.map((e) => `[unresolved-test-mock] ${e}`),
  ];

  if (errors.length > 0) {
    console.error("Frontend import/export integrity check failed:");
    for (const err of errors) {
      console.error(`  ${err}`);
    }
    process.exit(1);
  }
  console.log(
    "Frontend import/export integrity check passed (0 unresolved imports, 0 missing exports, 0 static test-fixture imports, 0 API imports from the UI, 0 unresolved test imports/mocks).",
  );
}
