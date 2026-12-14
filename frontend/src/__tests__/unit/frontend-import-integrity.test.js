import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { checkFrontendImports } from "../../../scripts/check-frontend-imports.mjs";

const SRC_ROOT = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../..",
);

describe("frontend import and export integrity (OME-2019)", () => {
  it("passes on the live frontend/src tree with zero missing exports or unresolved reachable imports", () => {
    const result = checkFrontendImports(SRC_ROOT);
    expect(result.unresolvedImports).toEqual([]);
    expect(result.missingExports).toEqual([]);
  });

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
});
