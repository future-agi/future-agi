import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import * as View from "../ExperimentAnalysisView";

const metric = {
  name: "answer_correctness",
  per_run: [
    { run_id: "A", value: 0.95, n: 20, expected_n: 20 },
    { run_id: "B", value: 0.9, n: 20, expected_n: 20 },
  ],
  vs_baseline: [],
};

const deltaOf = (run, analysis, pageBaseline) => {
  const cells = View.runCells(metric, { run_id: run }, analysis, pageBaseline);
  render(<div data-testid="cell">{cells.delta}</div>);
  return screen.getByTestId("cell");
};

describe("int12 Summary baseline row", () => {
  it("the page baseline reads Baseline even when no other run lines up", () => {
    expect(deltaOf("A", { baseline_run_id: null }, "A").textContent).toBe(
      "Baseline",
    );
  });

  it("a row with no pair shows a dash, never No baseline", () => {
    const cell = deltaOf("B", { baseline_run_id: "A" }, "A");
    expect(cell.textContent).toBe("—");
    expect(cell.textContent).not.toMatch(/No baseline/);
  });

  it("with no baseline picked the dash says why", () => {
    const cell = deltaOf("B", { baseline_run_id: null }, "none");
    expect(cell.textContent).toBe("—");
    expect(screen.getByTestId("summary-delta-none")).toBeTruthy();
  });
});
