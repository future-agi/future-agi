import { describe, it, expect } from "vitest";
import {
  buildSummaryRow,
  buildEvalSeries,
  countCoveredScenarios,
  deriveEvals,
} from "../summaryData";

// A run row as produced by `mapExecutions` (newest-first ordinal already
// stamped), extended with the run-level duration the summary table shows.
const run = {
  id: "ex1",
  executionId: "ex1",
  ordinal: 2,
  label: "Run 2",
  status: "passed",
  startedAt: "2026-01-13T16:40:00.000Z",
  finishedAt: "2026-01-13T16:42:10.000Z",
  total: 20,
  passed: 15,
  failed: 5,
  passRate: 75,
  agentVersion: "v2",
  durationS: 11.9,
};

describe("buildSummaryRow", () => {
  it("carries the run's pass rate and tasks and keeps its identity", () => {
    const row = buildSummaryRow(run, { task_success: 49, policy: 28 });
    expect(row.ordinal).toBe(2);
    expect(row.label).toBe("Run 2");
    expect(row.agentVersion).toBe("v2");
    expect(row.tasks).toBe(20);
    expect(row.passRate).toBe(75);
    expect(row.durationS).toBe(11.9);
    expect(row.at).toBe("2026-01-13T16:42:10.000Z"); // finishedAt preferred
    expect(row.scores).toEqual({ task_success: 49, policy: 28 });
  });

  it("leaves tokens and cost empty: the runs list has no field for them", () => {
    const row = buildSummaryRow(run, {});
    expect(row.tokens).toBeNull();
    expect(row.cost).toBeNull();
  });

  it("carries no columns the API has no data for", () => {
    const row = buildSummaryRow(run, {});
    expect(row).not.toHaveProperty("saidNotDone");
    expect(row).not.toHaveProperty("meanReturn");
  });

  it("carries the run's split and locked version for its tag", () => {
    const lockedVersion = { id: "lv1", label: "2026.11.1", locked: true };
    const row = buildSummaryRow({ ...run, split: "test", lockedVersion }, {});
    expect(row.split).toBe("test");
    expect(row.lockedVersion).toEqual(lockedVersion);
    expect(buildSummaryRow(run, {}).split).toBeNull();
    expect(buildSummaryRow(run, {}).lockedVersion).toBeNull();
  });

  it("shows no rate for a run the server scored nothing in", () => {
    expect(buildSummaryRow({ ...run, passRate: null }, {}).passRate).toBeNull();
  });

  // The worked example (2 passes, 1 world error on the linked hosted run, 1
  // unlinked error) plus one failed trial that did not start from the seeded
  // records, as `executionToRun` maps it (runs.test.jsx composes the two from
  // the raw row). The Pass column shows the run page's 2 of 3, not the trial
  // reliability's 2 of 2.
  it("shows the run page's pass rate in the Pass column, never the trial reliability", () => {
    const row = buildSummaryRow(
      {
        ...run,
        passRate: 66.67,
        passPassed: 2,
        passMeasured: 3,
        trialsPassed: 2,
        trialsEvaluated: 2,
      },
      {},
    );
    expect(row.passRate).toBe(66.67);
  });
});

describe("buildEvalSeries", () => {
  const rowsChrono = [
    { label: "Run 1", scores: { task_success: 40, policy: 55 } },
    { label: "Run 2", scores: { task_success: 49 } }, // policy missing → gap
  ];
  const evals = [
    { id: "task_success", name: "Task success", colorIndex: 0 },
    { id: "policy", name: "Policy adherence", colorIndex: 1 },
  ];

  it("builds one series per applied eval, carrying name and colour index", () => {
    const series = buildEvalSeries(rowsChrono, evals);
    expect(series).toHaveLength(2);
    expect(series[0]).toMatchObject({
      id: "task_success",
      name: "Task success",
      colorIndex: 0,
    });
  });

  it("reads each run's score for the eval and leaves a null gap when absent", () => {
    const series = buildEvalSeries(rowsChrono, evals);
    expect(series[0].data).toEqual([40, 49]);
    expect(series[1].data).toEqual([55, null]); // Run 2 has no policy score
  });

  it("returns no series when the environment has no applied evals", () => {
    expect(buildEvalSeries(rowsChrono, [])).toEqual([]);
  });
});

describe("deriveEvals", () => {
  const rows = [
    { scores: { task_success: 40, policy_adherence: 55 } },
    { scores: { task_success: 49 } },
  ];

  it("derives the eval set from the union of the runs' score keys, first-seen order", () => {
    const evals = deriveEvals(rows);
    expect(evals.map((e) => e.id)).toEqual([
      "task_success",
      "policy_adherence",
    ]);
  });

  it("humanises the score key into a sentence-case display name", () => {
    const [first, second] = deriveEvals(rows);
    expect(first.name).toBe("Task success");
    expect(second.name).toBe("Policy adherence");
  });

  it("assigns a distinct data-palette index per eval, in order", () => {
    const evals = deriveEvals(rows);
    expect(evals[0].colorIndex).toBe(0);
    expect(evals[1].colorIndex).toBe(1);
  });

  it("is empty when no run carries any score", () => {
    expect(deriveEvals([{ scores: {} }, {}])).toEqual([]);
  });
});

describe("countCoveredScenarios", () => {
  it("counts the distinct scenarios across runs that carry ids", () => {
    const rows = [{ scenarioIds: ["a", "b"] }, { scenarioIds: ["b", "c"] }];
    expect(countCoveredScenarios(rows, 20)).toBe(3);
  });

  it("counts every id once when runs overlap fully", () => {
    const rows = [{ scenarioIds: ["a", "b"] }, { scenarioIds: ["a", "b"] }];
    expect(countCoveredScenarios(rows, 20)).toBe(2);
  });

  it("skips a run without ids instead of falling back to the environment total", () => {
    const rows = [{ scenarioIds: ["a", "b"] }, { scenarioIds: [] }, {}];
    expect(countCoveredScenarios(rows, 20)).toBe(2);
  });

  it("falls back to the environment total only when no run carries ids", () => {
    expect(countCoveredScenarios([{ scenarioIds: [] }, {}], 20)).toBe(20);
    expect(countCoveredScenarios([], 20)).toBe(20);
    expect(countCoveredScenarios(undefined, 20)).toBe(20);
  });
});
