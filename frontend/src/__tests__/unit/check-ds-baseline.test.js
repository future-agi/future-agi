import { describe, it, expect } from "vitest";
import {
  evaluateBaseline,
  summarizeDsResults,
} from "../../../scripts/check-ds-baseline.mjs";

describe("DS lint baseline ratchet", () => {
  const baseline = {
    maxErrors: 646,
    maxFiles: 306,
    byRule: {
      "ds-no-non-solar-icon": 419,
      "ds-no-bare-dialog": 120,
      "no-restricted-syntax": 107,
    },
  };

  it("summarizes ESLint JSON results by rule bucket", () => {
    const summary = summarizeDsResults([
      {
        errorCount: 2,
        messages: [
          { severity: 2, ruleId: "ds-no-non-solar-icon" },
          { severity: 2, ruleId: "no-restricted-syntax" },
          { severity: 1, ruleId: "no-restricted-syntax" },
        ],
      },
      {
        errorCount: 1,
        messages: [{ severity: 2, ruleId: "ds-no-bare-dialog" }],
      },
    ]);
    expect(summary).toEqual({
      errors: 3,
      files: 2,
      byRule: {
        "ds-no-non-solar-icon": 1,
        "ds-no-bare-dialog": 1,
        "no-restricted-syntax": 1,
      },
    });
  });

  it("passes when current counts are at or below the committed baseline", () => {
    const verdict = evaluateBaseline(
      {
        errors: 646,
        files: 306,
        byRule: {
          "ds-no-non-solar-icon": 419,
          "ds-no-bare-dialog": 120,
          "no-restricted-syntax": 107,
        },
      },
      baseline,
    );
    expect(verdict.ok).toBe(true);
    expect(verdict.failures).toEqual([]);
  });

  it("fails when a PR raises total or per-rule DS errors above baseline", () => {
    const verdict = evaluateBaseline(
      {
        errors: 647,
        files: 306,
        byRule: {
          "ds-no-non-solar-icon": 420,
          "ds-no-bare-dialog": 120,
          "no-restricted-syntax": 107,
        },
      },
      baseline,
    );
    expect(verdict.ok).toBe(false);
    expect(verdict.failures.length).toBe(2);
  });
});
