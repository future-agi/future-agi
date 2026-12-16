// Compare Summary, round 3: the mixed-evaluator banner names the runs and
// offers the way out; a too-large comparison offers a real way to narrow it.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, within } from "src/utils/test-utils";
import {
  RUN_A,
  RUN_B,
  RUN_C,
  analysisRead,
  hooks,
  httpFailure,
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

const RUNS = [
  run(RUN_A, "#1", "gpt-4o"),
  run(RUN_B, "#2", "gpt-4o-mini"),
  run(RUN_C, "#3", "claude"),
];
const LATENCY = "99999999-9999-4999-8999-999999999999";
const mixed = (missing) =>
  analysisRead({
    runs: RUNS,
    metrics: [
      metric("h", "helpfulness", {
        [RUN_A]: 0.81,
        [RUN_B]: 0.76,
        [RUN_C]: 0.9,
      }),
    ],
    unshared: [
      {
        key: LATENCY,
        name: "latency_ms",
        scored_run_ids: RUNS.map((r) => r.run_id).filter(
          (id) => !missing.includes(id),
        ),
        missing_run_ids: missing,
      },
    ],
  });

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(cleanup);

describe("compare Summary mixed-evaluator banner", () => {
  it("names the runs that lack each evaluation", () => {
    state({ data: mixed([RUN_B, RUN_C]) });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    expect(
      screen.getByText(
        "Compared on 1 shared evaluation; Latency is missing on gpt-4o-mini (#2), claude (#3).",
      ),
    ).toBeVisible();
  });

  it("offers no action when fewer than two runs scored every evaluator", () => {
    const onNarrowRuns = vi.fn();
    state({ data: mixed([RUN_B, RUN_C]) });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C], onNarrowRuns });
    expect(
      screen.queryByRole("button", {
        name: "Show only runs with every evaluator",
      }),
    ).toBeNull();
  });

  it("hands over every run that scored all the evaluations", () => {
    const onNarrowRuns = vi.fn();
    state({ data: mixed([RUN_C]) });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C], onNarrowRuns });
    fireEvent.click(
      screen.getByRole("button", {
        name: "Show only runs with every evaluator",
      }),
    );
    expect(onNarrowRuns).toHaveBeenCalledWith([RUN_A, RUN_B]);
  });

  it("offers no action when the host gives none to take", () => {
    state({ data: mixed([RUN_C]) });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    expect(
      screen.queryByRole("button", {
        name: "Show only runs with every evaluator",
      }),
    ).toBeNull();
  });
});

describe("compare Summary too large", () => {
  it("offers Narrow examples as a link to the Data tab's filters", () => {
    state({
      isError: true,
      error: httpFailure(503, "Analysis exceeds the work bound; narrow it."),
    });
    renderSummary({ onCompareFewer: vi.fn() });
    const alert = screen.getByRole("alert");
    const link = within(alert).getByRole("link", { name: "Narrow examples" });
    expect(link).toHaveAttribute(
      "href",
      expect.stringMatching(/\/compare\/data$/),
    );
  });

  it("does not offer Narrow examples for an outage", () => {
    state({ isError: true, error: httpFailure(503, "Temporarily down.") });
    renderSummary();
    expect(screen.queryByRole("link", { name: "Narrow examples" })).toBeNull();
  });
});
