// Compare Summary: the page's notes sit in one line (not stacked banners),
// the pickers use the page header's words (Baseline / Candidate), and a
// pass/fail evaluation's mean reads as a percentage, as on the leaderboard.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "src/utils/test-utils";
import { LOW_SAMPLE_N } from "src/sections/common/Metrics/metricFormat";
import {
  RUN_A,
  RUN_B,
  analysisRead,
  hooks,
  idleStats,
  metric,
  renderSummary,
  setPhone,
  state,
} from "./round3Fixtures";
import { summaryFormatter, withDeclaredType } from "../summaryFormat";

vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: (...args) => hooks.analysis(...args),
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: (...args) => hooks.stats(...args),
}));

const M1 = "55555555-5555-4555-8555-555555555551";
const M2 = "55555555-5555-4555-8555-555555555552";

const lowSample = () => {
  const a = metric(M1, "answer_correctness", { [RUN_A]: 0.95, [RUN_B]: 0.9 });
  a.vs_baseline[0].n = 5;
  return [a];
};

const RUNNING = "Runs are still in progress.";
const SHARED = "Compared on 1 shared evaluation";
const LOW = `All reported comparisons use fewer than ${LOW_SAMPLE_N} trials.`;

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(cleanup);

describe("compare Summary notes", () => {
  for (const phone of [false, true]) {
    it(`folds running, shared-evaluation and low-sample notes into one line${phone ? " on a phone" : ""}`, () => {
      setPhone(phone);
      const read = analysisRead({
        metrics: lowSample(),
        unshared: [{ name: "latency_ms", missing_run_ids: [RUN_A] }],
      });
      state({ data: { ...read, running: true } });
      renderSummary({ onNarrowRuns: vi.fn() });
      const lines = screen.getAllByTestId("summary-info-line");
      expect(lines).toHaveLength(1);
      const line = lines[0];
      expect(line).toHaveTextContent(RUNNING);
      expect(line).toHaveTextContent(LOW);
      expect(line).toHaveTextContent(phone ? "1 shared evaluation" : SHARED);
      // None of them is a banner of its own.
      for (const text of [RUNNING, LOW]) {
        expect(
          screen.getByText(new RegExp(text)).closest('[role="alert"]'),
        ).toBeNull();
      }
      expect(
        screen.getByText(/shared evaluation/).closest('[role="alert"]'),
      ).toBeNull();
      setPhone(false);
    });
  }
});

describe("compare Summary pickers", () => {
  it("label the pickers Baseline and Candidate, as the page header does", () => {
    state({ data: analysisRead({ metrics: lowSample() }) });
    renderSummary();
    const row = screen.getByRole("region", { name: "Runs compared" });
    expect(within(row).getByText("Baseline")).toBeVisible();
    expect(within(row).getByText("Candidate")).toBeVisible();
    expect(screen.queryByText("Compare against")).toBeNull();
  });

  it("use the same words while the summary loads", () => {
    state({ isLoading: true });
    renderSummary();
    const pickers = screen.getByTestId("pickers-skeleton");
    expect(within(pickers).getByText("Baseline")).toBeInTheDocument();
    expect(within(pickers).queryByText("Compare against")).toBeNull();
  });
});

describe("compare Summary number format", () => {
  const defs = [
    {
      key: "eval:answer_correctness",
      output_type: "pass_fail",
      local_metric_ids: { [RUN_A]: M1, [RUN_B]: M1 },
    },
    { key: M2, output_type: "score" },
  ];

  it("shows a pass/fail evaluation's mean as a percentage", () => {
    state({
      data: analysisRead({
        metrics: [
          metric(M1, "answer_correctness", { [RUN_A]: 0.95, [RUN_B]: 0.9 }),
          metric(M2, "helpfulness", { [RUN_A]: 0.5, [RUN_B]: 0.6 }),
        ],
      }),
    });
    renderSummary({ metricDefs: defs });
    const pass = screen.getByRole("region", {
      name: "Metric Answer correctness",
    });
    expect(within(pass).getByText("95.0%")).toBeInTheDocument();
    expect(within(pass).queryByText("0.95")).toBeNull();
    const score = screen.getByRole("region", { name: "Metric Helpfulness" });
    expect(within(score).getByText("0.50")).toBeInTheDocument();
  });

  it("matches a definition by its key or by a run's own metric id", () => {
    const base = metric(M1, "answer_correctness", { [RUN_A]: 0.95 });
    expect(withDeclaredType(base, defs).output_type).toBe("pass_fail");
    expect(withDeclaredType({ ...base, key: M2 }, defs).output_type).toBe(
      "score",
    );
    expect(withDeclaredType(base, undefined)).toBe(base);
    expect(summaryFormatter(withDeclaredType(base, defs)).value(0.95)).toBe(
      "95.0%",
    );
  });
});
