import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC_DIR = resolve(HERE, "../..");

const REMOVED_DEAD_MOCK_FILES = [
  "_mock/_blog.js",
  "_mock/_calendar.js",
  "_mock/_files.js",
  "_mock/_invoice.js",
  "_mock/_job.js",
  "_mock/_mock.js",
  "_mock/_order.js",
  "_mock/_others.js",
  "_mock/_overview.js",
  "_mock/_product.js",
  "_mock/_tour.js",
  "_mock/_user.js",
  "_mock/assets.js",
  "_mock/evals.js",
  "_mock/index.js",
  "_mock/strategic_results.js",
  "_mock/map",
  "hooks/use-mocked-user.js",
];

const SOURCE_EXT = /\.(js|jsx|ts|tsx|mjs|cjs)$/;
const MOCK_IMPORT_RE =
  /(?:import\s+[^'"]*from\s+['"][^'"]*_mock[^'"]*['"]|import\(\s*['"][^'"]*_mock[^'"]*['"]\s*\)|require\(\s*['"][^'"]*_mock[^'"]*['"]\s*\))/g;

function walkProductionSource(dir, out = []) {
  for (const entry of readdirSync(dir)) {
    if (
      entry === "__tests__" ||
      entry === "__mocks__" ||
      entry === "__fixtures__" ||
      entry === "_mock" ||
      entry === "node_modules"
    ) {
      continue;
    }
    const full = join(dir, entry);
    const st = statSync(full);
    if (st.isDirectory()) {
      walkProductionSource(full, out);
    } else if (SOURCE_EXT.test(entry) && !entry.endsWith(".generated.js")) {
      out.push(full);
    }
  }
  return out;
}

describe("Production UI _mock sweep & isolation guard", () => {
  it("keeps all 19 dead template _mock files and use-mocked-user.js removed", () => {
    const survivors = REMOVED_DEAD_MOCK_FILES.filter((rel) =>
      existsSync(resolve(SRC_DIR, rel)),
    );
    expect(survivors).toEqual([]);
  });

  it("ensures zero production UI routes or modules import from _mock (except DEV-only MSW gate in main.jsx)", () => {
    const violations = [];
    for (const file of walkProductionSource(SRC_DIR)) {
      const rel = relative(SRC_DIR, file);
      const text = readFileSync(file, "utf8");
      const matches = text.match(MOCK_IMPORT_RE);
      if (!matches) continue;

      if (
        rel === "main.jsx" &&
        matches.length === 1 &&
        matches[0].includes("./_mock/api/browser") &&
        text.includes('import.meta.env.DEV') &&
        text.includes('import.meta.env.VITE_ENABLE_MSW === "true"')
      ) {
        continue;
      }
      violations.push(`${rel}: ${matches.join(", ")}`);
    }
    expect(violations).toEqual([]);
  });
});
