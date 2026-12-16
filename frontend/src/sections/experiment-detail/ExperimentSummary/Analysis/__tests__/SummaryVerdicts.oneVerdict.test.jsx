// One comparison, one verdict: a candidate whose success is too close to
// call is not also told "Don't ship" on the same row.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, renderWithRouter, screen } from "src/utils/test-utils";
import SummaryVerdicts from "../SummaryVerdicts";

const base = {
  run_id: "base",
  label: "#1",
  name: "Base",
  success_rate: 0.5,
  success_n: 10,
  success_tasks: 10,
  trials: 1,
  status: "completed",
};
const cand = {
  run_id: "cand",
  label: "#2",
  name: "Cand",
  success_rate: 0.5,
  success_n: 10,
  success_tasks: 10,
  trials: 1,
  status: "completed",
  tasks_vs_baseline: {
    cand_rate: 0.5,
    base_rate: 0.5,
    both: 10,
    compare: {
      significant: false,
      deltaPts: 0,
      worse: 2,
      better: 2,
      rows: [
        { n: 1, id: "r1", change: "worse" },
        { n: 2, id: "r2", change: "worse" },
        { n: 3, id: "r3", change: "better" },
        { n: 4, id: "r4", change: "better" },
      ],
    },
  },
};
const analysis = {
  runs: [base, cand],
  baseline_run_id: "base",
  candidate_run_id: "cand",
  noun: "task",
  verdicts: [],
};

afterEach(cleanup);

describe("Summary verdict", () => {
  it("shows one verdict per candidate, not too close to call beside don't ship", () => {
    renderWithRouter(
      <SummaryVerdicts analysis={analysis} candidateId="cand" />,
    );
    const text = document.body.textContent;
    expect(text).toMatch(/Too close to call/);
    expect(text).not.toMatch(/Don't ship/);
    expect(screen.queryByTestId("summary-ship-line")).toBeNull();
  });
});
