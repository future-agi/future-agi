import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";
import {
  evaluateBaseline,
  resolveDsArea,
  summarizeDsResults,
} from "../../scripts/check-ds-baseline.mjs";

describe("check-ds-baseline per-area ratchet (OME-1490)", () => {
  const rootDir = "/repo/frontend";

  it("groups files under src/sections/<area> and top-level src/<area>", () => {
    expect(
      resolveDsArea(
        "/repo/frontend/src/sections/experiment-detail/ExperimentData/ViewEvalDetailsModal.jsx",
        rootDir,
      ),
    ).toBe("sections/experiment-detail");
    expect(
      resolveDsArea(
        "/repo/frontend/src/sections/develop-detail/DataTab/DeleteColumn.jsx",
        rootDir,
      ),
    ).toBe("sections/develop-detail");
    expect(
      resolveDsArea("/repo/frontend/src/components/Foo.jsx", rootDir),
    ).toBe("components");
  });

  it("passes when totals, rules, and every area are at or below baseline", () => {
    const summary = summarizeDsResults(
      [
        {
          filePath: "/repo/frontend/src/sections/develop-detail/A.jsx",
          errorCount: 0,
          messages: [],
        },
        {
          filePath: "/repo/frontend/src/sections/observe/B.jsx",
          errorCount: 1,
          messages: [{ severity: 2, ruleId: "ds-no-bare-dialog" }],
        },
      ],
      rootDir,
    );
    const baseline = {
      maxErrors: 1,
      maxFiles: 1,
      byRule: {
        "ds-no-non-solar-icon": 0,
        "ds-no-bare-dialog": 1,
        "no-restricted-syntax": 0,
      },
      byArea: {
        "sections/develop-detail": 0,
        "sections/observe": 1,
      },
    };
    const verdict = evaluateBaseline(summary, baseline);
    expect(verdict.ok).toBe(true);
    expect(verdict.failures).toEqual([]);
  });

  it("fails when an area count rises even if total errors stay flat", () => {
    const summary = summarizeDsResults(
      [
        {
          filePath: "/repo/frontend/src/sections/develop-detail/A.jsx",
          errorCount: 1,
          messages: [{ severity: 2, ruleId: "ds-no-bare-dialog" }],
        },
        {
          filePath: "/repo/frontend/src/sections/observe/B.jsx",
          errorCount: 0,
          messages: [],
        },
      ],
      rootDir,
    );
    const baseline = {
      maxErrors: 1,
      maxFiles: 1,
      byRule: {
        "ds-no-non-solar-icon": 0,
        "ds-no-bare-dialog": 1,
        "no-restricted-syntax": 0,
      },
      byArea: {
        "sections/develop-detail": 0,
        "sections/observe": 1,
      },
    };
    const verdict = evaluateBaseline(summary, baseline);
    expect(verdict.ok).toBe(false);
    expect(
      verdict.failures.some((msg) => msg.includes("sections/develop-detail")),
    ).toBe(true);
  });

  it("fails when a previously unlisted area introduces DS errors", () => {
    const summary = summarizeDsResults(
      [
        {
          filePath:
            "/repo/frontend/src/sections/task-compare/DivergenceRibbon.jsx",
          errorCount: 2,
          messages: [
            { severity: 2, ruleId: "no-restricted-syntax" },
            { severity: 2, ruleId: "no-restricted-syntax" },
          ],
        },
      ],
      rootDir,
    );
    const baseline = {
      maxErrors: 10,
      maxFiles: 10,
      byRule: {
        "ds-no-non-solar-icon": 10,
        "ds-no-bare-dialog": 10,
        "no-restricted-syntax": 10,
      },
      byArea: {
        "sections/develop-detail": 0,
      },
    };
    const verdict = evaluateBaseline(summary, baseline);
    expect(verdict.ok).toBe(false);
    expect(
      verdict.failures.some((msg) => msg.includes("sections/task-compare")),
    ).toBe(true);
  });

  it("runs as a blocking CI step on dev and release branches", () => {
    const workflow = fs.readFileSync(
      path.resolve(process.cwd(), "../.github/workflows/frontend-develop.yml"),
      "utf8",
    );
    expect(workflow).toMatch(/run: yarn lint:ds:baseline/);
    expect(workflow).toMatch(/branches: \[[^\]]*"release\/\*"[^\]]*\]/);
  });
});
