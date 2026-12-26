// Compare Summary, round 3: copy that repeats is said once, at page level.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, within } from "src/utils/test-utils";
import {
  EVALUATOR_VERSION,
  RUN_A,
  RUN_B,
  analysisRead,
  hooks,
  idleStats,
  metric,
  renderSummary,
  run,
  setPhone,
  state,
} from "./round3Fixtures";

vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: (...args) => hooks.analysis(...args),
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: (...args) => hooks.stats(...args),
}));

const OTHER_VERSION = "88888888-8888-4888-8888-888888888888";
const two = () => [
  metric("a", "helpfulness", { [RUN_A]: 0.81, [RUN_B]: 0.76 }),
  metric("b", "relevance", { [RUN_A]: 0.7, [RUN_B]: 0.75 }),
];

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(cleanup);

describe("compare Summary repeated copy", () => {
  it("says the evaluator versions match once on the page, not on every card", () => {
    state({ data: analysisRead({ metrics: two() }) });
    renderSummary();
    fireEvent.click(
      screen.getByRole("button", { name: "More about these numbers" }),
    );
    expect(
      screen.getAllByText(/scored with the same evaluator version/i),
    ).toHaveLength(1);
    expect(screen.queryAllByText(/^Mean over scored trials\./)).toHaveLength(0);
  });

  it("still warns on the card whose runs used different evaluator versions", () => {
    const mixed = two();
    mixed[1].per_run[1].evaluator_version_id = OTHER_VERSION;
    state({ data: analysisRead({ metrics: mixed }) });
    renderSummary();
    const card = screen.getByRole("region", { name: "Metric Relevance" });
    expect(
      within(card).getByText(/different evaluator versions/i),
    ).toBeVisible();
    expect(
      screen.queryByText(/All runs were scored with the same evaluator/i),
    ).toBeNull();
    expect(
      within(
        screen.getByRole("region", { name: "Metric Helpfulness" }),
      ).queryByText(/evaluator version/i),
    ).toBeNull();
  });

  it("warns when a version was not recorded", () => {
    const unrecorded = two();
    unrecorded.forEach((m) =>
      m.per_run.forEach((item) => {
        item.evaluator_version_id = null;
      }),
    );
    state({ data: analysisRead({ metrics: unrecorded }) });
    renderSummary();
    fireEvent.click(
      screen.getByRole("button", { name: "More about these numbers" }),
    );
    expect(screen.getAllByText(/version was not recorded/i).length).toBe(1);
    expect(EVALUATOR_VERSION).toBeTruthy();
  });

  it("shows a run's status only when it is not completed", () => {
    const runs = [
      run(RUN_A, "#1", "Baseline run"),
      run(RUN_B, "#2", "Candidate run", "failed"),
    ];
    state({ data: analysisRead({ runs, metrics: two() }) });
    renderSummary();
    expect(screen.queryAllByText("completed")).toHaveLength(0);
    expect(screen.getAllByText("failed").length).toBeGreaterThan(0);
  });

  it("shows no completed label on the phone cards either", () => {
    setPhone(true);
    state({ data: analysisRead({ metrics: two() }) });
    renderSummary();
    expect(screen.queryAllByText("completed")).toHaveLength(0);
  });

  it("explains low sample with the n it needs", () => {
    const mixed = two();
    mixed[1].vs_baseline[0].n = 30;
    state({ data: analysisRead({ metrics: mixed }) });
    renderSummary();
    const card = screen.getByRole("region", { name: "Metric Helpfulness" });
    const flag = within(card).getByText("low sample (under 30 trials)");
    fireEvent.focus(flag);
    expect(
      screen.getAllByLabelText(/fewer than 30 trials/i).length,
    ).toBeGreaterThan(0);
  });
});
