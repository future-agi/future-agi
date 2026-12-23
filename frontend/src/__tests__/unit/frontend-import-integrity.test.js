import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import {
  checkDistBundle,
  checkFrontendImports,
  loadMockBaseline,
} from "../../../scripts/check-frontend-imports.mjs";

const SRC_ROOT = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../..",
);
const MOCK_BASELINE_PATH = path.resolve(
  SRC_ROOT,
  "../scripts/frontend-test-mock-baseline.json",
);

// The live check reads every file under frontend/src in one synchronous pass,
// so its time grows with the tree: about 14 s on a pull request shard, and
// past the 30 s default on a push shard, where coverage is collected.
const LIVE_TREE_TIMEOUT_MS = 120_000;

describe("frontend import and export integrity (OME-2019)", () => {
  it(
    "passes on the live frontend/src tree with zero missing exports or unresolved reachable imports",
    () => {
      const mockBaseline = loadMockBaseline(MOCK_BASELINE_PATH);
      const result = checkFrontendImports(SRC_ROOT, { mockBaseline });
      expect(result.unresolvedImports).toEqual([]);
      expect(result.missingExports).toEqual([]);
      expect(result.staticTestFixtureImports).toEqual([]);
      expect(result.upwardApiImports).toEqual([]);
      expect(result.unresolvedTestImports).toEqual([]);
      expect(result.unresolvedTestMocks).toEqual([]);
    },
    LIVE_TREE_TIMEOUT_MS,
  );

  it("detects missing named exports and unresolved relative imports while ignoring commented imports", () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "fe-import-check-"));
    try {
      fs.writeFileSync(
        path.join(tmp, "reviewView.js"),
        "export const saveLine = () => ({});\n",
      );
      fs.writeFileSync(
        path.join(tmp, "main.jsx"),
        [
          "import { nextVersion } from \"./reviewView\";",
          "import RightSectionAuth from \"./RightSectionAuth\";",
          "// import { ignoredCommentedExport } from \"./reviewView\";",
          "/* import \"./ignoredBlockComment\"; */",
          "export { nextVersion, RightSectionAuth };",
        ].join("\n"),
      );

      const result = checkFrontendImports(tmp);
      expect(result.missingExports).toEqual([
        "main.jsx imports { nextVersion } from reviewView.js",
      ]);
      expect(result.unresolvedImports).toEqual([
        "main.jsx cannot resolve \"./RightSectionAuth\"",
      ]);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  it("flags static test-fixture imports in production modules while allowing gated dynamic imports", () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "fe-fixture-check-"));
    try {
      fs.mkdirSync(path.join(tmp, "test-fixtures"), { recursive: true });
      fs.writeFileSync(
        path.join(tmp, "test-fixtures", "preset.js"),
        "export const PREVIEW = {};\n",
      );
      fs.writeFileSync(
        path.join(tmp, "staticProd.js"),
        "import { PREVIEW } from \"./test-fixtures/preset\";\nexport default PREVIEW;\n",
      );
      fs.writeFileSync(
        path.join(tmp, "dynamicProd.js"),
        "const mod = false ? await import(\"./test-fixtures/preset\") : {};\nexport default mod;\n",
      );

      const result = checkFrontendImports(tmp);
      expect(result.staticTestFixtureImports).toEqual([
        "staticProd.js statically imports test-fixtures module \"./test-fixtures/preset\"",
      ]);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  it("flags multi-line static test-fixture imports in production modules", () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "fe-fixture-multiline-"));
    try {
      fs.mkdirSync(path.join(tmp, "test-fixtures"), { recursive: true });
      fs.writeFileSync(
        path.join(tmp, "test-fixtures", "preset.js"),
        "export const PREVIEW = {};\nexport const OTHER = {};\n",
      );
      fs.writeFileSync(
        path.join(tmp, "multiLineProd.js"),
        "import {\n  PREVIEW,\n  OTHER,\n} from \"./test-fixtures/preset\";\nexport default { PREVIEW, OTHER };\n",
      );

      const result = checkFrontendImports(tmp);
      expect(result.staticTestFixtureImports).toEqual([
        "multiLineProd.js statically imports test-fixtures module \"./test-fixtures/preset\"",
      ]);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  it("flags imports from sections, pages and components in the one-way API folders", () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "fe-api-layer-"));
    const write = (file, lines) => {
      const full = path.join(tmp, file);
      fs.mkdirSync(path.dirname(full), { recursive: true });
      fs.writeFileSync(full, `${lines.join("\n")}\n`);
    };
    const uiImport = "import { X } from \"src/sections/simulate/x\";";
    try {
      write("sections/simulate/x.js", ["export const X = 1;"]);
      write("pages/y.js", ["export const Y = 1;"]);
      write("components/z.js", ["export const Z = 1;"]);
      write("utils/w.js", ["export const W = 1;"]);
      write("api/simulate-environments/runs.js", [
        "import {",
        "  X,",
        "} from \"src/sections/simulate/x\";",
        "import { Y } from \"../../pages/y\";",
        "import { W } from \"src/utils/w\";",
        "// import { Z } from \"src/components/z\";",
        "export { X, Y, W };",
      ]);
      write("api/simulate-environments/_fixtures/sample.js", [
        "export { Z } from \"src/components/z\";",
      ]);
      write("api/rl-training/rlTraining.ts", [
        "export const load = () => import(\"src/sections/simulate/x\");",
      ]);
      write("api/simulate-environments/__tests__/runs.test.js", [uiImport]);
      write("api/other/free.js", [uiImport, "export default X;"]);

      expect(checkFrontendImports(tmp).upwardApiImports.sort()).toEqual([
        "api/rl-training/rlTraining.ts imports \"src/sections/simulate/x\"",
        "api/simulate-environments/_fixtures/sample.js imports \"src/components/z\"",
        "api/simulate-environments/runs.js imports \"../../pages/y\"",
        "api/simulate-environments/runs.js imports \"src/sections/simulate/x\"",
      ]);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  it("flags unresolved static imports and vi.mock targets in test files unless baselined", () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "fe-test-mock-check-"));
    try {
      fs.writeFileSync(path.join(tmp, "realTarget.js"), "export const ok = 1;\n");
      fs.writeFileSync(
        path.join(tmp, "sample.test.js"),
        [
          "import { missing } from \"./missingModule\";",
          "vi.mock(\"./realTarget\", () => ({ ok: 2 }));",
          "vi.mock(\"./brokenTarget\", () => ({}));",
          "vi.mock(\"./legacyVirtual\", () => ({}));",
        ].join("\n"),
      );

      const result = checkFrontendImports(tmp, {
        mockBaseline: new Set(["sample.test.js -> ./legacyVirtual"]),
      });
      expect(result.unresolvedTestImports).toEqual([
        "sample.test.js cannot resolve \"./missingModule\"",
      ]);
      expect(result.unresolvedTestMocks).toEqual([
        "sample.test.js -> ./brokenTarget",
      ]);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  it("fails checkDistBundle when test-fixture markers leak into built JS assets", () => {
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "fe-dist-check-"));
    try {
      const assetsDir = path.join(tmp, "assets");
      fs.mkdirSync(assetsDir, { recursive: true });
      fs.writeFileSync(path.join(assetsDir, "clean-123.js"), "console.log('ok');\n");
      expect(checkDistBundle(tmp).leaks).toEqual([]);

      fs.writeFileSync(
        path.join(assetsDir, "leaked-456.js"),
        "const m = 'gpt-6-luna-2026-09';\n",
      );
      expect(checkDistBundle(tmp).leaks).toEqual([
        "assets/leaked-456.js contains test-fixture marker \"gpt-6-luna-2026-09\"",
      ]);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });
});
