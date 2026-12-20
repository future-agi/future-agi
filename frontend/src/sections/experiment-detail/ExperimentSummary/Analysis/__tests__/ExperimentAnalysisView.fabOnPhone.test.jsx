// The floating Falcon button covers the evaluation cards on a phone, so the
// compare Summary hides it there and leaves it alone on wider screens.
import React from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  within,
} from "src/utils/test-utils";
import ExperimentAnalysisView from "../ExperimentAnalysisView";

const hooks = vi.hoisted(() => ({
  analysis: vi.fn(),
  stats: vi.fn(),
  hide: vi.fn(),
}));
vi.mock("src/sections/common/ux/useFabGutter", async (importOriginal) => ({
  ...(await importOriginal()),
  useHideFab: hooks.hide,
}));
vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: hooks.analysis,
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: hooks.stats,
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const VERSION = "22222222-2222-4222-8222-222222222222";
const RUN_A = "33333333-3333-4333-8333-333333333333";
const RUN_B = "44444444-4444-4444-8444-444444444444";
const METRIC = "55555555-5555-4555-8555-555555555555";
const EVALUATOR_VERSION = "66666666-6666-4666-8666-666666666666";
const available = { state: "available", reason: null };
const unavailable = { state: "unavailable", reason: "Not compared here." };

const run = (runId, label, name) => ({
  run_id: runId,
  dataset_id: DATASET,
  dataset_version_id: VERSION,
  experiment_id: null,
  label,
  name,
  status: "completed",
  task_kind: "prompt",
  planned_trials: 20,
  recorded_trials: 20,
  missing_trials: 0,
});
const perRun = (runId, value) => ({
  run_id: runId,
  value,
  n: 20,
  expected_n: 20,
  missing_n: 0,
  unavailable_reason: null,
  evaluator_version_id: EVALUATOR_VERSION,
  ci95: null,
  score_status_counts: { assessed: 20 },
});

function readyAnalysis() {
  const runs = [
    run(RUN_A, "#1", "Baseline run"),
    run(RUN_B, "#2", "Candidate run"),
  ];
  return {
    dataset_id: DATASET,
    running: false,
    runs,
    baseline_run_id: RUN_A,
    baseline_label: "#1",
    candidate_run_id: RUN_B,
    examples_in_view: 20,
    examples_total: 20,
    scope: { complete: true, population: "full_filtered_plan" },
    metrics: [
      {
        key: METRIC,
        name: "output-check",
        family: "eval",
        aggregation: "assessed_trial_mean",
        denominator_unit: "example_trial",
        higher_is_better: true,
        pass_threshold: 0.5,
        per_run: [perRun(RUN_A, 0.8), perRun(RUN_B, 0.9)],
        vs_baseline: [
          {
            baseline_run_id: RUN_A,
            run_id: RUN_B,
            delta: 0.1,
            n: 20,
            expected_n: 20,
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
      groups: [],
      total: 0,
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

const httpFailure = (statusCode, message) => ({
  status: false,
  message,
  detail: message,
  statusCode,
  transportCode: "ERR_BAD_RESPONSE",
});

let refetch;
const state = (patch) =>
  hooks.analysis.mockReturnValue({
    data: undefined,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch,
    ...patch,
  });

const phone = (on) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: on && /max-width/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};

beforeEach(() => {
  vi.clearAllMocks();
  refetch = vi.fn();
  phone(false);
  hooks.stats.mockReturnValue({
    data: undefined,
    isPending: false,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  });
});
afterEach(cleanup);

function renderSummary(props = {}) {
  return renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/develop/:dataset/compare/summary"
        element={
          <ExperimentAnalysisView
            datasetId={DATASET}
            runIds={[RUN_A, RUN_B]}
            baselineId={RUN_A}
            mode="compare"
            {...props}
          />
        }
      />
    </Routes>,
    { route: `/dashboard/develop/${DATASET}/compare/summary` },
  );
}

describe("compare Summary and the floating assistant button", () => {
  it("hides the button on a phone", () => {
    phone(true);
    state({ data: readyAnalysis() });
    renderSummary();
    expect(hooks.hide).toHaveBeenLastCalledWith(true);
  });

  it("leaves the button alone on a wide screen", () => {
    phone(false);
    state({ data: readyAnalysis() });
    renderSummary();
    expect(hooks.hide).toHaveBeenLastCalledWith(false);
  });
});
