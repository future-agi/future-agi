import { describe, it, expect } from "vitest";
import {
  baselineForRow,
  baselineRowIds,
  buildRunFilterFields,
  buildSummaryRow,
  buildEvalSeries,
  countCoveredScenarios,
  deriveEvals,
  matchesRunFilters,
  normalizeRunFilters,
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

  it("forwards tokens and cost when present and keeps them null when absent", () => {
    const absent = buildSummaryRow(run, {});
    expect(absent.tokens).toBeNull();
    expect(absent.cost).toBeNull();

    const cost = {
      credits: 0.05,
      basis: "list_rate",
      state: "final",
      reason: null,
    };
    const populated = buildSummaryRow({ ...run, tokens: 1069, cost }, {});
    expect(populated.tokens).toBe(1069);
    expect(populated.cost).toEqual(cost);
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
  // unlinked error), as `executionToRun` maps it (runs.test.jsx composes the
  // two from the raw row). The Pass column shows the run page's 2 of 3, with
  // the unlinked error counted as failed, not the trial reliability's 2 of 2.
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
    expect(row.passPassed).toBe(2);
    expect(row.passMeasured).toBe(3);
    expect(buildSummaryRow(run, {}).passPassed).toBeNull();
    expect(buildSummaryRow(run, {}).passMeasured).toBeNull();
  });

  it("carries capacityQueue onto the summary row when waiting for capacity", () => {
    const capacityQueue = {
      state: "waiting_for_capacity",
      position: 2,
      reason: "platform_capacity",
    };
    expect(
      buildSummaryRow({ ...run, capacityQueue }, {}).capacityQueue,
    ).toEqual(capacityQueue);
    expect(buildSummaryRow(run, {}).capacityQueue).toBeNull();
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

describe("baselineForRow and baselineRowIds", () => {
  const mk = (id, ordinal, envLabel, suiteLabel = "v1", extra = {}) =>
    buildSummaryRow({
      id,
      executionId: id,
      ordinal,
      label: `Run ${ordinal}`,
      runState: "finished",
      passRate: 70,
      scenarioPassRate: 60,
      scenarioCounts: { passed: 6, flaky: 1, failed: 3, scored: 10 },
      environmentVersion: { id: envLabel, label: envLabel },
      suiteVersion: { id: suiteLabel, label: suiteLabel },
      ...extra,
    });

  const base1 = {
    id: "a",
    executionId: "a",
    ordinal: 1,
    label: "Run 1",
    passRate: 50,
    scenarioPassRate: 40,
    scenarioCounts: { flaky: 3 },
  };
  const base3 = {
    id: "c",
    executionId: "c",
    ordinal: 3,
    label: "Run 3",
    passRate: 65,
    scenarioPassRate: 55,
    scenarioCounts: { flaky: 2 },
  };

  it("returns row.defaultBaseline when it is older, and null for self or newer defaults", () => {
    const row1 = mk("a", 1, "v1", "v1", { defaultBaseline: base1 });
    const row2 = mk("b", 2, "v1", "v1", { defaultBaseline: base1 });
    const rowWithNewer = mk("b", 2, "v1", "v1", { defaultBaseline: base3 });

    expect(baselineForRow(row2)).toEqual(base1);
    expect(baselineForRow(row1)).toBeNull();
    expect(baselineForRow(rowWithNewer)).toBeNull();
  });

  it("returns a valid picked baseline on the same version and null on another version", () => {
    const row3 = mk("c", 3, "v1", "v1", { defaultBaseline: base1 });
    const picked = mk("b", 2, "v1", "v1", { defaultBaseline: base1 });
    const otherVersion = mk("d", 4, "v1", "v2", { defaultBaseline: base1 });

    expect(baselineForRow(row3, picked)).toEqual(picked);
    expect(baselineForRow(picked, picked)).toBeNull();
    expect(baselineForRow(otherVersion, picked)).toBeNull();
  });

  it("falls back to defaultBaseline when the picked baseline is grading or unscored", () => {
    const row3 = mk("c", 3, "v1", "v1", { defaultBaseline: base1 });
    const gradingPick = mk("b", 2, "v1", "v1", { runState: "grading" });
    const unscoredPick = mk("b", 2, "v1", "v1", {
      passRate: null,
      scenarioPassRate: null,
    });

    expect(baselineForRow(row3, gradingPick)).toEqual(base1);
    expect(baselineForRow(row3, unscoredPick)).toEqual(base1);
  });

  it("returns the valid pick in baselineRowIds, and falls back to self-default rows when invalid", () => {
    const row3 = mk("c", 3, "v2", "v1", { defaultBaseline: base3 });
    const row2 = mk("b", 2, "v1", "v1", { defaultBaseline: base1 });
    const row1 = mk("a", 1, "v1", "v1", { defaultBaseline: base1 });
    const rows = [row3, row2, row1];

    expect([...baselineRowIds(rows, row2)]).toEqual(["b"]);
    expect([
      ...baselineRowIds(rows, mk("b", 2, "v1", "v1", { runState: "grading" })),
    ]).toEqual(expect.arrayContaining(["a", "c"]));
    expect([
      ...baselineRowIds(
        rows,
        mk("b", 2, "v1", "v1", { passRate: null, scenarioPassRate: null }),
      ),
    ]).toEqual(expect.arrayContaining(["a", "c"]));
  });
});

describe("buildRunFilterFields, normalizeRunFilters and matchesRunFilters", () => {
  it("offers only properties that have choices in the index or active filters and supports positive and negative filters", () => {
    const rows = [
      buildSummaryRow({
        id: "r2",
        agentVersion: "v2",
        runState: "finished",
        environmentVersion: { id: "e3", label: "v3" },
        suiteVersion: { id: "s1", label: "v1" },
        startedFrom: "CI",
        startedBy: "Vel",
      }),
      buildSummaryRow({
        id: "r1",
        agentVersion: "v1",
        runState: "timed_out",
      }),
    ];

    const fields = buildRunFilterFields(rows);
    expect(fields.map((f) => f.label)).toEqual([
      "Agent version",
      "Status",
      "Environment version",
      "Started from",
      "Started by",
    ]);
    expect(
      buildRunFilterFields([
        buildSummaryRow({ id: "bare", agentVersion: "v1" }),
      ]).map((f) => f.label),
    ).toEqual(["Agent version"]);

    const withActiveEnv = buildRunFilterFields(
      [buildSummaryRow({ id: "bare", agentVersion: "v1" })],
      { env: ["environment v9 · scenarios v9"] },
    );
    expect(withActiveEnv.find((f) => f.value === "env")).toEqual({
      value: "env",
      label: "Environment version",
      type: "enum",
      choices: ["environment v9 · scenarios v9"],
    });

    expect(matchesRunFilters(rows[0], { agent: ["v2"], via: ["CI"] })).toBe(
      true,
    );
    expect(matchesRunFilters(rows[1], { status_not: ["Timed out"] })).toBe(
      false,
    );
  });

  it("normalizes null to {} and returns filter objects unchanged", () => {
    expect(normalizeRunFilters(null)).toEqual({});
    const active = { agent: ["v2"], status_not: ["Timed out"] };
    expect(normalizeRunFilters(active)).toBe(active);
  });
});
