/* eslint-env node */
import { fileURLToPath } from "node:url";
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

import {
  areaForFile,
  evaluateBaseline,
  summarizeDsResults,
} from "../../scripts/check-ds-baseline.mjs";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");

describe("DS lint baseline ratchet", () => {
  it("groups files by product area", () => {
    const root = "/repo/frontend";
    expect(
      areaForFile("/repo/frontend/src/sections/experiment-detail/results/Grid.jsx", root),
    ).toBe("sections/experiment-detail");
    expect(
      areaForFile("/repo/frontend/src/sections/develop-detail/DataTab/Row.jsx", root),
    ).toBe("sections/develop-detail");
    expect(areaForFile("/repo/frontend/src/pages/dashboard/Home.jsx", root)).toBe("pages");
    expect(areaForFile("/repo/frontend/src/components/dialog/Box.jsx", root)).toBe("components");
  });

  it("passes when total, rule, and per-area counts are at or below baseline", () => {
    const root = "/repo/frontend";
    const summary = summarizeDsResults(
      [
        {
          filePath: "/repo/frontend/src/sections/develop-detail/Foo.jsx",
          errorCount: 2,
          messages: [
            { severity: 2, ruleId: "ds-no-bare-dialog" },
            { severity: 2, ruleId: "no-restricted-syntax" },
          ],
        },
      ],
      root,
    );
    const verdict = evaluateBaseline(summary, {
      maxErrors: 2,
      maxFiles: 1,
      byRule: { "ds-no-bare-dialog": 1, "no-restricted-syntax": 1 },
      byArea: { "sections/develop-detail": 2 },
    });
    expect(verdict.ok).toBe(true);
    expect(verdict.failures).toEqual([]);
  });

  it("fails when an area DS error count rises even if total stays within budget", () => {
    const root = "/repo/frontend";
    const summary = summarizeDsResults(
      [
        {
          filePath: "/repo/frontend/src/sections/experiment-detail/results/Grid.jsx",
          errorCount: 2,
          messages: [
            { severity: 2, ruleId: "no-restricted-syntax" },
            { severity: 2, ruleId: "no-restricted-syntax" },
          ],
        },
      ],
      root,
    );
    const verdict = evaluateBaseline(summary, {
      maxErrors: 10,
      maxFiles: 5,
      byRule: { "no-restricted-syntax": 10 },
      byArea: { "sections/experiment-detail": 1 },
    });
    expect(verdict.ok).toBe(false);
    expect(verdict.failures.some((msg) => msg.includes("sections/experiment-detail"))).toBe(true);
  });

  it("fails when a previously clean area introduces new DS lint errors", () => {
    const root = "/repo/frontend";
    const summary = summarizeDsResults(
      [
        {
          filePath: "/repo/frontend/src/sections/task-compare/DivergenceRibbon.jsx",
          errorCount: 1,
          messages: [{ severity: 2, ruleId: "no-restricted-syntax" }],
        },
      ],
      root,
    );
    const verdict = evaluateBaseline(summary, {
      maxErrors: 10,
      maxFiles: 5,
      byRule: { "no-restricted-syntax": 10 },
      byArea: {},
    });
    expect(verdict.ok).toBe(false);
    expect(verdict.failures.some((msg) => msg.includes("sections/task-compare"))).toBe(true);
  });

  it("runs as a blocking CI ratchet in frontend-develop.yml including release/* branches", () => {
    const wf = fs.readFileSync(
      path.join(REPO_ROOT, ".github/workflows/frontend-develop.yml"),
      "utf8",
    );
    expect(wf).toContain('"release/*"');
    expect(wf).toContain("yarn lint:ds:baseline");
  });
});
