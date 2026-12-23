// Dataset Summary readers (L8, §3.14): snake_case in, one row per eval out.
import { describe, it, expect } from "vitest";
import {
  bestAgreementFor,
  camelizeKeys,
  failingText,
  flattenEvalStats,
  pct,
  toMiniHistogram,
} from "../summaryApi";
import { defaultPair } from "../JudgeHumanMatrix";

// The shape of GET dataset/<id>/eval-stats/: futureagi/tfc/utils/functions.py
// get_eval_stats, get_score_stats and get_pass_fail_stats.
const stats = [
  {
    id: "T1",
    name: "groundedness_policy_kb",
    output_type: "score",
    total_avg: 79,
    result: [
      {
        id: "E2",
        name: "Groundedness",
        total_cells: 245,
        output: {
          p5: 0.1,
          p10: 0.2,
          p20: 0.4,
          p30: 0.6,
          p40: 0.7,
          p50: 0.8,
          p60: 0.85,
          p70: 0.9,
          p80: 0.95,
          p90: 1,
          p95: 1,
          p100: 1,
        },
      },
    ],
  },
  {
    id: "T0",
    name: "correctness_vs_reference",
    output_type: "Pass/Fail",
    total_pass_rate: 80,
    total_fail_rate: 18.8,
    total_error_rate: 1.2,
    total_unknown_rate: 0,
    total_error_count: 3,
    total_unknown_count: 0,
    status: "error",
    result: [
      {
        id: "E1",
        name: "Correctness",
        total_cells: 250,
        output: {
          pass: 80,
          fail: 18.8,
          error: 1.2,
          unknown: 0,
          pass_count: 200,
          fail_count: 47,
          error_count: 3,
          unknown_count: 0,
          status: "error",
        },
      },
    ],
  },
];

describe("dataset Summary readers", () => {
  it("flattens eval-stats into overview rows", () => {
    const [g, c] = flattenEvalStats(stats);
    expect(c).toMatchObject({
      id: "E1",
      name: "Correctness",
      passFail: true,
      passRate: 0.8,
      scored: 250,
      errors: 3,
      failing: 47,
      failingFilters: [],
    });
    // What a score eval does not send stays unknown, never 0.
    expect(g).toMatchObject({
      id: "E2",
      name: "Groundedness",
      passFail: false,
      passRate: null,
      mean: null,
      scored: 245,
      errors: null,
      failing: null,
      failingFilters: [],
    });
  });

  it("words the failing rows by threshold and direction", () => {
    const [g, c] = flattenEvalStats(stats);
    const scored = { ...g, passThreshold: 0.7, failing: 38 };
    expect(failingText(c)).toBe("47 rows fail");
    expect(failingText(scored)).toBe("38 rows below 0.70");
    expect(failingText({ ...scored, higherIsBetter: false, failing: 1 })).toBe(
      "1 row above 0.70",
    );
  });

  it("formats missing values as a dash, never NaN", () => {
    expect(pct(null)).toBe("—");
    expect(pct(0.8449)).toBe("84.5%");
    expect(
      toMiniHistogram([{ x0: 0, x1: 0.1, count: 3 }], false).bins[0].counts
        .rows,
    ).toBe(3);
  });

  it("camelizes keys but leaves values", () => {
    expect(
      camelizeKeys({
        dataset_coverage: 41,
        labels: [{ label_name: "Correct?" }],
      }),
    ).toEqual({
      datasetCoverage: 41,
      labels: [{ labelName: "Correct?" }],
    });
  });

  it("picks the judge-vs-human pair: dataset eval order, then most rows", () => {
    const pairs = [
      { eval_id: "E2", label_id: "L1", n: 96, agreement_pct: 0.69 },
      { eval_id: "E1", label_id: "L1", n: 96, agreement_pct: 0.84 },
      { eval_id: "E1", label_id: "L2", n: 40, agreement_pct: 0.9 },
    ];
    expect(defaultPair(pairs, ["E1", "E2"]).label_id).toBe("L1");
    expect(bestAgreementFor(pairs, "E1").agreement_pct).toBe(0.84);
    expect(bestAgreementFor(pairs, "E9")).toBeNull();
  });
});

describe("R3 evals table helpers", () => {
  it("kappa bands and sentence", async () => {
    const { kappaBand, kappaText } = await import("../summaryApi");
    expect(kappaBand(0.62)).toEqual({ word: "substantial", tone: "good" });
    expect(kappaBand(0.17).tone).toBe("poor");
    expect(kappaText(0.62, 96)).toMatch(
      /^Cohen's kappa 0\.62 = substantial agreement on 96 paired rows\./,
    );
  });
  it("sorts lowest pass rate first; missing last", async () => {
    const { sortEvalRows } = await import("../summaryApi");
    const rows = [
      { id: "a", name: "Tone", passRate: 0.898 },
      { id: "b", name: "Correctness", passRate: 0.808 },
      { id: "c", name: "New", passRate: null },
    ];
    expect(sortEvalRows(rows, "passRate", "asc").map((r) => r.id)).toEqual([
      "b",
      "a",
      "c",
    ]);
    expect(sortEvalRows(rows, "name", "asc")[0].id).toBe("b");
  });
  it("pct/num use the one formatter", async () => {
    const { pct, num } = await import("../summaryApi");
    expect(pct(0.8082)).toBe("80.8%");
    expect(pct(null)).toBe("—");
    expect(num(0.6249)).toBe("0.62");
  });
});
