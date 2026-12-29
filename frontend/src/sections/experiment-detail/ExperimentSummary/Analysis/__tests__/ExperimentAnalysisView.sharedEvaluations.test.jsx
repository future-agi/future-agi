// The Summary compares runs on the evaluations every run scores and says which
// evaluation is missing on how many runs, instead of refusing the whole page.
import React from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderWithRouter, screen } from "src/utils/test-utils";
import { adaptRunAnalysis } from "src/api/develop/analysis";
import ExperimentAnalysisView from "../ExperimentAnalysisView";
import { setPhone } from "./round3Fixtures";

const hooks = vi.hoisted(() => ({ analysis: vi.fn(), stats: vi.fn() }));
vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: hooks.analysis,
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: hooks.stats,
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const DATASET_VERSION = "22222222-2222-4222-8222-222222222222";
const RUN_A = "33333333-3333-4333-8333-333333333333";
const RUN_B = "44444444-4444-4444-8444-444444444444";
const METRIC = "55555555-5555-4555-8555-555555555555";
const EVALUATOR_VERSION = "66666666-6666-4666-8666-666666666666";
const EXAMPLE = "77777777-7777-4777-8777-777777777777";

const available = { state: "available", reason: null };
const unavailable = { state: "unavailable", reason: "Not compared here." };

const run = (runId, label, name) => ({
  run_id: runId,
  dataset_id: DATASET,
  dataset_version_id: DATASET_VERSION,
  experiment_id: null,
  label,
  name,
  status: "completed",
  task_kind: "prompt",
  planned_trials: 2,
  recorded_trials: 2,
  missing_trials: 0,
});

const perRun = (runId, value) => ({
  run_id: runId,
  value,
  n: 2,
  expected_n: 2,
  missing_n: 0,
  unavailable_reason: null,
  evaluator_version_id: EVALUATOR_VERSION,
  ci95: null,
  score_status_counts: { assessed: 2 },
});

// The analysis read as the walk saw it: run numbers as labels, the names the
// Data tab shows, and one evaluation that #2 failed once.
function analysisWith({
  runs = [
    run(RUN_A, "#1", "Run A-gpt-4o-mini"),
    run(RUN_B, "#2", "Run B-gpt-4o-mini"),
  ],
  metricName = "output-check",
} = {}) {
  return {
    dataset_id: DATASET,
    running: false,
    runs,
    baseline_run_id: RUN_A,
    baseline_label: runs[0].label,
    candidate_run_id: RUN_B,
    examples_in_view: 2,
    examples_total: 2,
    scope: { complete: true, population: "full_filtered_plan" },
    metrics: [
      {
        key: METRIC,
        name: metricName,
        family: "eval",
        aggregation: "assessed_trial_mean",
        denominator_unit: "example_trial",
        higher_is_better: true,
        pass_threshold: 0.5,
        per_run: [perRun(RUN_A, 1), perRun(RUN_B, 0.5)],
        vs_baseline: [
          {
            baseline_run_id: RUN_A,
            run_id: RUN_B,
            delta: -0.5,
            n: 2,
            expected_n: 2,
            ci95: null,
            p_value: null,
            significant: null,
            availability: available,
          },
        ],
      },
    ],
    verdicts: [],
    default_evals: [],
    breakdown_options: [],
    preference: null,
    human: null,
    agent: null,
    worklist: null,
    breakdown: null,
    pattern: null,
    root_causes: null,
    observed_failures: {
      groups: [
        {
          run_id: RUN_B,
          metric: METRIC,
          failed_trials: 1,
          assessed_trials: 2,
          examples_total: 1,
          example_ids: [EXAMPLE],
          examples_has_more: false,
          causal: false,
        },
      ],
      total: 1,
      has_more: false,
      availability: available,
    },
    availability: {
      uncertainty: unavailable,
      candidate: unavailable,
      root_causes: unavailable,
      ops: unavailable,
      actions: unavailable,
      preference: unavailable,
      human: unavailable,
      agent: unavailable,
      worklist: unavailable,
      breakdown: unavailable,
    },
  };
}

let analysis;

beforeEach(() => {
  vi.clearAllMocks();
  analysis = analysisWith();
  hooks.analysis.mockImplementation(() => ({
    data: analysis,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }));
  hooks.stats.mockReturnValue({
    data: {
      column_config: [{ name: "output-check" }],
      table_data: [],
      metadata: { is_winner_chosen: false },
    },
    isPending: false,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  });
});

afterEach(() => {
  cleanup();
});

function renderSummary() {
  return renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/develop/experiment/:experimentId/summary"
        element={
          <ExperimentAnalysisView
            datasetId={DATASET}
            runIds={[RUN_A, RUN_B]}
            baselineId={RUN_A}
            mode="experiment"
          />
        }
      />
    </Routes>,
    { route: "/dashboard/develop/experiment/E1/summary" },
  );
}

const LATENCY = "88888888-8888-4888-8888-888888888888";

describe("Summary over runs that score different evaluations", () => {
  it("says what it compared on and which evaluation is missing on which runs", () => {
    analysis = {
      ...analysisWith(),
      unshared_evaluators: [
        {
          key: LATENCY,
          name: "Latency",
          scored_run_ids: [RUN_B],
          missing_run_ids: [RUN_A],
        },
      ],
    };
    expect(() =>
      adaptRunAnalysis({ status: true, result: analysis }),
    ).not.toThrow();
    renderSummary();

    expect(
      screen.getByText(
        "Compared on 1 shared evaluation; Latency is missing on Run A-gpt-4o-mini (#1).",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/cannot be compared/)).toBeNull();
  });

  it("on a phone the note is short: run numbers instead of full names, so it fits two lines with its action", () => {
    setPhone(true);
    analysis = {
      ...analysisWith(),
      unshared_evaluators: [
        {
          key: LATENCY,
          name: "Latency",
          scored_run_ids: [RUN_B],
          missing_run_ids: [RUN_A],
        },
      ],
    };
    renderSummary();
    expect(
      screen.getByText("1 shared evaluation; Latency is missing on #1."),
    ).toBeVisible();
    setPhone(false);
  });

  it("shows no note when every run scores the same evaluations", () => {
    analysis = { ...analysisWith(), unshared_evaluators: [] };
    renderSummary();

    expect(screen.queryByText(/shared evaluation/)).toBeNull();
  });

  it("rejects an unshared evaluation that names a run outside the analysis", () => {
    const bad = {
      ...analysisWith(),
      unshared_evaluators: [
        {
          key: LATENCY,
          name: "Latency",
          scored_run_ids: [EXAMPLE],
          missing_run_ids: [RUN_A],
        },
      ],
    };
    expect(() => adaptRunAnalysis({ status: true, result: bad })).toThrow();
  });
});
