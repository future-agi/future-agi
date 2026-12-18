import { describe, it, expect } from "vitest";
import { trialTooltip } from "../MatrixCell";
import fs from "node:fs";
import path from "node:path";

describe("MatrixCell accessibility and failure tooltip", () => {
  it("uses text 'failed' instead of typed '✕' in trialTooltip", () => {
    const cell = {
      trials: [0],
      failed_evals: [["accuracy"]],
      passed_evals: [[]],
      cost_usd: [0.01],
      wall_ms: [250],
    };
    const tip = trialTooltip(cell, 0, { metricNames: { accuracy: "Accuracy" } });
    expect(tip).toContain("Accuracy failed");
    expect(tip).not.toContain("✕");
  });

  it("includes an aria-label on the bolt interruption marker", () => {
    const src = fs.readFileSync(
      path.resolve(import.meta.dirname, "../MatrixCell.jsx"),
      "utf8",
    );
    expect(src).toContain(
      "aria-label={`Interruption: kept talking over the caller ${call.kept} of ${call.bargeIns ?? 0} times`}",
    );
  });
});
