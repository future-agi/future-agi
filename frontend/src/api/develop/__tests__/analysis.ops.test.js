import { describe, expect, it } from "vitest";
import { adaptRunAnalysis } from "../analysis";

const DATASET = "11111111-1111-4111-8111-111111111111";
const VERSION = "22222222-2222-4222-8222-222222222222";
const RUN_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const RUN_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const available = { state: "available", reason: null };
const off = (reason) => ({ state: "unavailable", reason });

const versus = (patch = {}) => ({
  run_id: RUN_B,
  baseline_run_id: RUN_A,
  delta: 100,
  n: 2,
  n_shared: 2,
  ci95: null,
  p_value: null,
  significant: null,
  availability: available,
  ...patch,
});

const envelope = (comparison) => ({
  status: true,
  result: {
    dataset_id: DATASET,
    running: false,
    runs: [RUN_A, RUN_B].map((runId, i) => ({
      run_id: runId,
      dataset_id: DATASET,
      dataset_version_id: VERSION,
      experiment_id: null,
      label: `#${i + 1}`,
      name: null,
      status: "completed",
      task_kind: "prompt",
      planned_trials: 2,
      recorded_trials: 2,
      missing_trials: 0,
    })),
    metrics: [],
    verdicts: [],
    default_evals: [],
    breakdown_options: [],
    baseline_run_id: RUN_A,
    baseline_label: "#1",
    candidate_run_id: RUN_B,
    examples_in_view: 2,
    examples_total: 2,
    scope: { complete: true, population: "full_filtered_plan" },
    preference: null,
    human: null,
    agent: null,
    worklist: null,
    breakdown: null,
    pattern: null,
    root_causes: null,
    observed_failures: null,
    ops: [
      {
        key: "ops:latency",
        name: "Latency",
        family: "ops",
        higher_is_better: false,
        per_run: [RUN_A, RUN_B].map((runId) => ({
          run_id: runId,
          value: 200,
          p50: 200,
          p99: null,
          n: 2,
          expected_n: 2,
        })),
        vs_baseline: [comparison],
      },
    ],
    availability: {
      uncertainty: off("x"),
      candidate: available,
      root_causes: off("x"),
      ops: available,
      actions: off("x"),
      preference: off("x"),
      human: off("x"),
      agent: off("x"),
      worklist: off("x"),
      breakdown: off("x"),
    },
  },
});

describe("adaptRunAnalysis ops comparisons", () => {
  it("accepts a well-formed comparison", () => {
    expect(() => adaptRunAnalysis(envelope(versus()))).not.toThrow();
    expect(() =>
      adaptRunAnalysis(
        envelope(versus({ ci95: [1, 2], significant: true, p_value: 0.1 })),
      ),
    ).not.toThrow();
  });

  it.each([
    ["a text delta", { delta: "100" }],
    ["a NaN delta", { delta: Number.NaN }],
    ["a negative n_shared", { n_shared: -1 }],
    ["a fractional n_shared", { n_shared: 1.5 }],
    ["a malformed ci95", { ci95: ["a", 2] }],
    ["a text significant flag", { significant: "yes" }],
  ])("rejects %s", (_name, patch) => {
    expect(() => adaptRunAnalysis(envelope(versus(patch)))).toThrow(
      /ops\.vs_baseline/,
    );
  });
});
