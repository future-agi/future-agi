// Shared fixtures for the compare Summary round 3 tests: an analysis read with
// a latency evaluation (declared in milliseconds), a score and a pass rate.
import React from "react";
import { Route, Routes } from "react-router-dom";
import { vi } from "vitest";
import { renderWithRouter } from "src/utils/test-utils";
import ExperimentAnalysisView from "../ExperimentAnalysisView";

export const DATASET = "11111111-1111-4111-8111-111111111111";
export const VERSION = "22222222-2222-4222-8222-222222222222";
export const RUN_A = "33333333-3333-4333-8333-333333333333";
export const RUN_B = "44444444-4444-4444-8444-444444444444";
export const RUN_C = "77777777-7777-4777-8777-777777777777";
export const EVALUATOR_VERSION = "66666666-6666-4666-8666-666666666666";
const available = { state: "available", reason: null };
const unavailable = { state: "unavailable", reason: "Not compared here." };

export const hooks = { analysis: vi.fn(), stats: vi.fn() };

export const run = (runId, label, name, status = "completed") => ({
  run_id: runId,
  dataset_id: DATASET,
  dataset_version_id: VERSION,
  experiment_id: null,
  label,
  name,
  status,
  task_kind: "prompt",
  planned_trials: 20,
  recorded_trials: 20,
  missing_trials: 0,
});

export const perRun = (runId, value, version = EVALUATOR_VERSION) => ({
  run_id: runId,
  value,
  n: 20,
  expected_n: 20,
  missing_n: 0,
  unavailable_reason: null,
  evaluator_version_id: version,
  ci95: null,
  score_status_counts: { assessed: 20 },
});

export const pair = (runId, delta, baseline = RUN_A) => ({
  baseline_run_id: baseline,
  run_id: runId,
  delta,
  n: 20,
  expected_n: 20,
  ci95: null,
  p_value: null,
  significant: null,
  availability: available,
});

export const metric = (key, name, values, extra = {}) => ({
  key,
  name,
  family: "eval",
  aggregation: "assessed_trial_mean",
  denominator_unit: "example_trial",
  higher_is_better: true,
  pass_threshold: null,
  per_run: Object.entries(values).map(([id, value]) => perRun(id, value)),
  vs_baseline: Object.entries(values)
    .filter(([id]) => id !== RUN_A)
    .map(([id, value]) => pair(id, value - values[RUN_A])),
  ...extra,
});

export function analysisRead({ runs, metrics, unshared } = {}) {
  const runList = runs ?? [
    run(RUN_A, "#1", "Baseline run"),
    run(RUN_B, "#2", "Candidate run"),
  ];
  return {
    dataset_id: DATASET,
    running: false,
    runs: runList,
    baseline_run_id: RUN_A,
    baseline_label: "#1",
    candidate_run_id: RUN_B,
    examples_in_view: 20,
    examples_total: 20,
    scope: { complete: true, population: "full_filtered_plan" },
    metrics: metrics ?? [],
    unshared_evaluators: unshared,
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

export const httpFailure = (statusCode, message, extra = {}) => ({
  status: false,
  message,
  detail: message,
  statusCode,
  transportCode: "ERR_BAD_RESPONSE",
  ...extra,
});

export const state = (patch, refetch = vi.fn()) =>
  hooks.analysis.mockReturnValue({
    data: undefined,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch,
    ...patch,
  });

export const setPhone = (on) => {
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

export const idleStats = () =>
  hooks.stats.mockReturnValue({
    data: undefined,
    isPending: false,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  });

export function renderSummary(props = {}, options = {}) {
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
    { route: `/dashboard/develop/${DATASET}/compare/summary`, ...options },
  );
}
