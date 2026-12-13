import { describe, expect, it } from "vitest";
import {
  completionOf,
  pickHeadline,
  successOf,
} from "../leaderboardHeadline";

describe("leaderboardHeadline external run scored pass rate", () => {
  const makeUploadedRun = ({ id, createdAt, passed, total = 30 }) => ({
    run_id: id,
    experiment_id: "exp-1",
    label: `#${id}`,
    name: `Uploaded ${id}`,
    status: "completed",
    source: "external",
    created_at: createdAt,
    progress: { done: total, total },
    // Completion-only success_rate (all 30 rows finished without execution error)
    success_rate: { passed: total, total },
    metrics: {
      aggregates: {
        exact_answer: {
          passed,
          total,
          mean: passed / total,
        },
        "ops:cost": { sum: 0.0 },
      },
    },
  });

  it("prefers the 30/30 run over a newer 25/30 uploaded run", () => {
    const run1 = makeUploadedRun({
      id: "1",
      createdAt: "2026-12-12T10:00:00Z",
      passed: 30,
    });
    const run2 = makeUploadedRun({
      id: "2",
      createdAt: "2026-12-12T10:05:00Z",
      passed: 25,
    });

    expect(successOf(run1)).toEqual({ passed: 30, total: 30, rate: 1 });
    expect(successOf(run2)).toEqual({
      passed: 25,
      total: 30,
      rate: 25 / 30,
    });
    expect(completionOf(run2)).toEqual({ done: 30, total: 30, rate: 1 });

    // Result must not depend on which run is newer
    expect(pickHeadline([run1, run2]).candidate.run_id).toBe("1");
    expect(pickHeadline([run2, run1]).candidate.run_id).toBe("1");
  });
});


describe("leaderboardHeadline real historyCatalog and runs API shapes", () => {
  it("picks run #1 (100%) over newer run #2 (25/30) with task_kind=external and {avg, n}", () => {
    const run1 = {
      run_id: "run-1",
      name: "Run #1",
      task_kind: "external",
      status: "completed",
      created_at: "2026-12-12T01:00:00Z",
      success_rate: { passed: 30, total: 30 },
      progress: { done: 30, total: 30 },
      metrics: {
        aggregates: {
          "Exact answer": { avg: 1.0, n: 30, rule: "assessed_trial_mean" },
        },
      },
    };
    const run2 = {
      run_id: "run-2",
      name: "Run #2",
      task_kind: "external",
      status: "completed",
      created_at: "2026-12-12T02:00:00Z",
      success_rate: { passed: 30, total: 30 },
      progress: { done: 30, total: 30 },
      metrics: {
        aggregates: {
          "Exact answer": { avg: 25 / 30, n: 30, rule: "assessed_trial_mean" },
        },
      },
    };

    expect(successOf(run1)).toEqual({ passed: 30, total: 30, rate: 1 });
    expect(successOf(run2)).toEqual({ passed: 25, total: 30, rate: 25 / 30 });
    expect(completionOf(run2)).toEqual({ done: 30, total: 30, rate: 1 });

    // Order-independent winner selection
    expect(pickHeadline([run1, run2])?.candidate?.run_id).toBe("run-1");
    expect(pickHeadline([run2, run1])?.candidate?.run_id).toBe("run-1");
  });

  it("supports raw runs API metric shape {value, n, rule}", () => {
    const run = {
      id: "run-api",
      task_kind: "external",
      success_rate: { passed: 30, total: 30 },
      metrics: {
        "Exact answer": { value: 25 / 30, n: 30, rule: "assessed_trial_mean" },
      },
    };
    expect(successOf(run)).toEqual({ passed: 25, total: 30, rate: 25 / 30 });
  });
});
