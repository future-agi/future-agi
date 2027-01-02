/* eslint-disable react/prop-types */
import React from "react";
import { useForm } from "react-hook-form";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  render,
  renderWithRouter,
  screen,
  within,
} from "src/utils/test-utils";
import ExperimentAnalysisView from "../ExperimentAnalysisView";
import { resolveSavedRanking } from "../summaryNames";
import SliderRow from "src/sections/common/SliderRow/SliderRow";
import SliderRowState from "src/sections/common/SliderRow/SliderRowState";

const hooks = vi.hoisted(() => ({ analysis: vi.fn(), stats: vi.fn() }));
vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: hooks.analysis,
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: hooks.stats,
}));
vi.mock(
  "src/sections/experiment-detail/ExperimentSummary/ChooseWinnerDrawer",
  () => ({ default: () => null }),
);
vi.mock(
  "src/sections/experiment-detail/ExperimentSummary/RunInCIPanel",
  () => ({ default: () => null }),
);
vi.mock("src/components/iconify", () => ({ default: () => null }));

const DATASET = "11111111-1111-4111-8111-111111111111";
const VERSION = "22222222-2222-4222-8222-222222222222";
const EXPERIMENT = "33333333-3333-4333-8333-333333333333";
const RUN_29 = "44444444-4444-4444-8444-444444444444";
const RUN_30 = "55555555-5555-4555-8555-555555555555";
const VARIANT_A = "66666666-6666-4666-8666-666666666666";
const VARIANT_B = "77777777-7777-4777-8777-777777777777";
const SNAPSHOT_DS = "88888888-8888-4888-8888-888888888888";
const METRIC = "99999999-9999-4999-8999-999999999999";
const EVAL_VER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";

const available = { state: "available", reason: null };
const unavailable = { state: "unavailable", reason: "Not compared here." };

const analysisRun = (runId, label, name = "stub-support") => ({
  run_id: runId,
  dataset_id: DATASET,
  dataset_version_id: VERSION,
  experiment_id: EXPERIMENT,
  label,
  name,
  status: "completed",
  task_kind: "prompt",
  planned_trials: 2,
  recorded_trials: 2,
  missing_trials: 0,
});

const catalogRun = (
  runId,
  label,
  variantId,
  promptName,
  model = "stub-support",
) => ({
  run_id: runId,
  label,
  name: model,
  native_variant_id: variantId,
  task_kind: "prompt",
  recorded_target: {
    target_type: "prompt",
    target: {
      prompt_id: `p-${variantId}`,
      prompt_name: promptName,
      prompt_version_id: `pv-${variantId}`,
      prompt_version_name: "v1",
      model,
      model_params: { temperature: 0.2 },
    },
  },
});

const perRun = (runId, value) => ({
  run_id: runId,
  value,
  n: 2,
  expected_n: 2,
  missing_n: 0,
  unavailable_reason: null,
  evaluator_version_id: EVAL_VER,
  ci95: null,
  score_status_counts: { assessed: 2 },
});

const ANALYSIS = {
  dataset_id: DATASET,
  running: false,
  runs: [analysisRun(RUN_29, "#29"), analysisRun(RUN_30, "#30")],
  baseline_run_id: RUN_29,
  baseline_label: "#29",
  candidate_run_id: RUN_30,
  examples_in_view: 2,
  examples_total: 2,
  scope: { complete: true, population: "full_filtered_plan" },
  metrics: [
    {
      key: METRIC,
      name: "Levenshtein similarity",
      family: "eval",
      aggregation: "assessed_trial_mean",
      denominator_unit: "example_trial",
      higher_is_better: true,
      pass_threshold: 0.5,
      per_run: [perRun(RUN_29, 0.4), perRun(RUN_30, 0.85)],
      vs_baseline: [
        {
          baseline_run_id: RUN_29,
          run_id: RUN_30,
          delta: 0.45,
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
  observed_failures: null,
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

beforeEach(() => {
  vi.clearAllMocks();
  hooks.analysis.mockReturnValue({
    data: ANALYSIS,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  });
});

afterEach(cleanup);

function renderSummary({ stats, runs, snapshotDatasetId = null }) {
  hooks.stats.mockReturnValue({
    data: stats,
    isPending: false,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  });
  return renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/develop/experiment/:experimentId/summary"
        element={
          <ExperimentAnalysisView
            datasetId={DATASET}
            runIds={[RUN_29, RUN_30]}
            runs={runs}
            experimentRuns={runs}
            snapshotDatasetId={snapshotDatasetId}
            baselineId={RUN_29}
            mode="experiment"
          />
        }
      />
    </Routes>,
    {
      route: `/dashboard/develop/experiment/${EXPERIMENT}/summary`,
    },
  );
}

describe("Choose winner saved ranking matches runs by ID", () => {
  it("matches each rank to one run when runs share prompt and model", () => {
    const runs = [
      catalogRun(RUN_29, "#29", VARIANT_A, "Friendly steps"),
      catalogRun(RUN_30, "#30", VARIANT_B, "Friendly steps"),
    ];
    const stats = {
      column_config: [{ name: "Levenshtein similarity" }],
      table_data: [
        {
          dataset_id: VARIANT_A,
          experiment_dataset_name: "stub-support",
          rank: 2,
        },
        {
          dataset_id: VARIANT_B,
          experiment_dataset_name: "stub-support",
          rank: 1,
        },
      ],
      metadata: { is_winner_chosen: true },
    };

    renderSummary({ stats, runs });

    const ranking = screen.getByRole("region", { name: "Saved ranking" });
    expect(
      within(ranking).getByText(
        "Winner: Friendly steps v1 × stub-support (#30)",
      ),
    ).toBeVisible();
    expect(ranking.textContent).not.toContain("#30, #29");
    expect(ranking.textContent).not.toContain("#29, #30");

    const rows = within(ranking)
      .getAllByRole("row")
      .slice(1)
      .map((row) =>
        within(row)
          .getAllByRole("cell")
          .map((cell) => cell.textContent),
      );
    expect(rows).toEqual([
      ["1", "Friendly steps v1 × stub-support (#30)"],
      ["2", "Friendly steps v1 × stub-support (#29)"],
    ]);

    const table = screen.getByRole("table", {
      name: "Values for Levenshtein similarity",
    });
    expect(
      within(table).getByText("Friendly steps v1 × stub-support (#29)"),
    ).toBeVisible();
    expect(
      within(table).getByText("Friendly steps v1 × stub-support (#30)"),
    ).toBeVisible();
  });

  it("keeps model names visible for the same prompt on two models", () => {
    hooks.analysis.mockReturnValue({
      data: {
        ...ANALYSIS,
        runs: [
          analysisRun(RUN_29, "#29", "gpt-4o-mini"),
          analysisRun(RUN_30, "#30", "claude-sonnet"),
        ],
      },
      isLoading: false,
      isFetching: false,
      isError: false,
      error: null,
      refetch: vi.fn(),
    });
    const runs = [
      catalogRun(RUN_29, "#29", VARIANT_A, "Friendly steps", "gpt-4o-mini"),
      catalogRun(RUN_30, "#30", VARIANT_B, "Friendly steps", "claude-sonnet"),
    ];
    const stats = {
      column_config: [{ name: "Levenshtein similarity" }],
      table_data: [
        {
          dataset_id: VARIANT_A,
          experiment_dataset_name: "gpt-4o-mini",
          rank: 2,
        },
        {
          dataset_id: VARIANT_B,
          experiment_dataset_name: "claude-sonnet",
          rank: 1,
        },
      ],
      metadata: { is_winner_chosen: true },
    };

    renderSummary({ stats, runs });

    const ranking = screen.getByRole("region", { name: "Saved ranking" });
    expect(
      within(ranking).getByText(
        "Winner: Friendly steps v1 × claude-sonnet (#30)",
      ),
    ).toBeVisible();
    const rows = within(ranking)
      .getAllByRole("row")
      .slice(1)
      .map((row) =>
        within(row)
          .getAllByRole("cell")
          .map((cell) => cell.textContent),
      );
    expect(rows).toEqual([
      ["1", "Friendly steps v1 × claude-sonnet (#30)"],
      ["2", "Friendly steps v1 × gpt-4o-mini (#29)"],
    ]);
  });

  it("excludes snapshot base column rows and re-numbers real runs", () => {
    const runs = [
      catalogRun(RUN_29, "#29", VARIANT_A, "Friendly steps"),
      catalogRun(RUN_30, "#30", VARIANT_B, "Short answer"),
    ];
    const stats = {
      column_config: [{ name: "Levenshtein similarity" }],
      table_data: [
        {
          dataset_id: SNAPSHOT_DS,
          experiment_dataset_name: "expected_answer",
          rank: 1,
        },
        {
          dataset_id: VARIANT_B,
          experiment_dataset_name: "stub-support",
          rank: 2,
        },
        {
          dataset_id: VARIANT_A,
          experiment_dataset_name: "stub-support",
          rank: 3,
        },
      ],
      metadata: { is_winner_chosen: true },
    };

    renderSummary({ stats, runs, snapshotDatasetId: SNAPSHOT_DS });

    const ranking = screen.getByRole("region", { name: "Saved ranking" });
    expect(
      within(ranking).getByText("Winner: Short answer v1 × stub-support (#30)"),
    ).toBeVisible();
    expect(ranking.textContent).not.toContain("expected_answer");

    const rows = within(ranking)
      .getAllByRole("row")
      .slice(1)
      .map((row) =>
        within(row)
          .getAllByRole("cell")
          .map((cell) => cell.textContent),
      );
    expect(rows).toEqual([
      ["1", "Short answer v1 × stub-support (#30)"],
      ["2", "Friendly steps v1 × stub-support (#29)"],
    ]);
  });

  it("keeps unfetched real variants instead of promoting rank 2 to 1", () => {
    const runs = [catalogRun(RUN_29, "#29", VARIANT_A, "Friendly steps")];
    const stats = {
      table_data: [
        {
          dataset_id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
          experiment_dataset_name: "Unfetched variant",
          rank: 1,
        },
        {
          dataset_id: SNAPSHOT_DS,
          experiment_dataset_name: "expected_answer",
          rank: 2,
        },
        {
          dataset_id: VARIANT_A,
          experiment_dataset_name: "stub-support",
          rank: 3,
        },
      ],
      metadata: { is_winner_chosen: true },
    };
    const resolved = resolveSavedRanking(stats, runs, runs, {
      snapshotDatasetId: SNAPSHOT_DS,
    });
    expect(resolved.map((r) => [r.rank, r.displayName])).toEqual([
      [1, "Unfetched variant"],
      [2, "Friendly steps v1 × stub-support (#29)"],
    ]);
  });

  it("never steals an ID-backed run when an unmatched row shares name", () => {
    const runs = [catalogRun(RUN_29, "#29", VARIANT_A, "Friendly steps")];
    const stats = {
      table_data: [
        {
          dataset_id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
          experiment_dataset_name: "stub-support",
          rank: 1,
        },
        {
          dataset_id: VARIANT_A,
          experiment_dataset_name: "stub-support",
          rank: 2,
        },
      ],
      metadata: { is_winner_chosen: true },
    };
    const resolved = resolveSavedRanking(stats, runs, runs, {
      snapshotDatasetId: SNAPSHOT_DS,
    });
    expect(resolved.map((r) => [r.rank, r.displayName])).toEqual([
      [1, "stub-support"],
      [2, "Friendly steps v1 × stub-support (#29)"],
    ]);
  });

  it("never joins duplicate labels in legacy fallback without IDs", () => {
    const legacyStats = {
      table_data: [
        {
          dataset_id: "legacy-1",
          experiment_dataset_name: "stub-support",
          rank: 1,
        },
        {
          dataset_id: "legacy-2",
          experiment_dataset_name: "stub-support",
          rank: 2,
        },
      ],
      metadata: { is_winner_chosen: true },
    };
    const resolved = resolveSavedRanking(legacyStats, ANALYSIS.runs, []);
    expect(resolved.map((r) => [r.rank, r.displayName])).toEqual([
      [1, "stub-support"],
      [2, "stub-support"],
    ]);
  });
});

describe("SliderRow accessible labels", () => {
  function WeightsForm() {
    const { control } = useForm({
      defaultValues: {
        response_time: 1,
        completion_tokens: 2,
        total_tokens: 3,
        levenshtein: 8,
        custom_weight: 5,
        override_weight: 4,
      },
    });
    return (
      <div>
        <SliderRow
          control={control}
          fieldName="response_time"
          label="Average Response Time"
          min={0}
          max={10}
        />
        <SliderRow
          control={control}
          fieldName="completion_tokens"
          label="Completion tokens"
          min={0}
          max={10}
        />
        <SliderRow
          control={control}
          fieldName="total_tokens"
          label="Total tokens"
          min={0}
          max={10}
        />
        <SliderRow
          control={control}
          fieldName="levenshtein"
          label="Levenshtein similarity"
          min={0}
          max={10}
        />
        <SliderRow
          control={control}
          fieldName="custom_weight"
          label=""
          min={0}
          max={10}
        />
        <SliderRow
          control={control}
          fieldName="override_weight"
          label="Ignored label"
          aria-label="Custom override"
          min={0}
          max={10}
        />
        <SliderRowState
          label="Top P"
          value={0.9}
          onChange={() => {}}
          min={0}
          max={1}
          step={0.1}
        />
      </div>
    );
  }

  it("gives each slider its own accessible name instead of Temperature", () => {
    render(<WeightsForm />);
    expect(
      screen.getByRole("slider", { name: "Average Response Time" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("slider", { name: "Completion tokens" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("slider", { name: "Total tokens" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("slider", { name: "Levenshtein similarity" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("slider", { name: "custom_weight" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("slider", { name: "Custom override" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("slider", { name: "Top P" })).toBeInTheDocument();
    expect(screen.queryByRole("slider", { name: "Temperature" })).toBeNull();
  });
});
