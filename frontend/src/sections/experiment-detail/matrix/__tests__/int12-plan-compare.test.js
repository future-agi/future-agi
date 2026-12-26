// Compare runs: the run list and the compare page use one rule to decide
// which picked runs line up (planCompare). Picking 3 runs where the oldest
// sits in another group anchors the baseline in the group most picked runs
// share, so the page never opens with a single run compared.
import { describe, expect, it } from "vitest";
import { comparableRunIds, planCompare } from "../comparableRuns";
import { resolveComparePlan } from "../../results/comparePlan";
import { compareSelection } from "src/sections/develop-detail/ExperimentTab/leaderboardModel";

const A = "11111111-1111-4111-8111-111111111111";
const B = "22222222-2222-4222-8222-222222222222";
const C = "33333333-3333-4333-8333-333333333333";
const RUNS = [
  {
    run_id: A,
    created_at: "2026-01-01T00:00:00Z",
    comparison_group: "plan-old",
  },
  {
    run_id: B,
    created_at: "2026-01-02T00:00:00Z",
    comparison_group: "plan-new",
  },
  {
    run_id: C,
    created_at: "2026-01-03T00:00:00Z",
    comparison_group: "plan-new",
  },
];

describe("planCompare: one rule for which picked runs line up", () => {
  it("anchors the baseline in the group most picked runs share", () => {
    const plan = planCompare(RUNS);
    expect(plan.baselineId).toBe(B);
    expect(plan.runIds).toEqual([B, C]);
    expect(plan.leftOut).toEqual([A]);
    expect(plan.reason).toMatch(/left out/);
    expect(plan.reason).toMatch(/line up/);
  });

  it("says nothing when every picked run lines up", () => {
    const plan = planCompare(RUNS.slice(1));
    expect(plan.baselineId).toBe(B);
    expect(plan.leftOut).toEqual([]);
    expect(plan.reason).toBeNull();
  });

  it("keeps a pinned baseline when its group is as large as any other", () => {
    const plan = planCompare(RUNS.slice(1), C);
    expect(plan.baselineId).toBe(C);
    expect(plan.runIds).toEqual([C, B]);
    expect(plan.leftOut).toEqual([]);
  });

  it("says no two runs line up when every picked run stands alone", () => {
    const plan = planCompare([
      { ...RUNS[0] },
      { ...RUNS[1], comparison_group: "plan-x" },
    ]);
    expect(plan.runIds.length).toBeLessThan(2);
    expect(plan.reason).toMatch(/line up/);
  });

  it("the run list picks the same baseline and runs the page will compare", () => {
    const sel = compareSelection(RUNS, null);
    const plan = planCompare(RUNS);
    expect(sel.baselineId).toBe(plan.baselineId);
    expect(sel.runIds).toEqual(plan.runIds);
    expect(sel.leftOut).toEqual([A]);
    expect(sel.error).toBeNull();
  });

  it("the run list refuses a pick where no two runs line up", () => {
    const sel = compareSelection(
      [RUNS[0], { ...RUNS[1], comparison_group: "plan-x" }],
      null,
    );
    expect(sel.error).toMatch(/line up/);
  });

  it("the compare page opens a link without a baseline on the same baseline", () => {
    const ids = [A, B, C];
    const plan = resolveComparePlan(ids, { runs: RUNS });
    expect(plan.baselineId).toBe(planCompare(RUNS).baselineId);
    expect(plan.shownIds).toEqual([B, C]);
    expect(plan.leftOut).toEqual([A]);
  });

  it("the read filter keeps the group of a baseline the caller already resolved", () => {
    expect(comparableRunIds([A, B, C], { baselineId: A, runs: RUNS })).toEqual({
      runIds: [A],
      left: [B, C],
    });
  });

  it("the page's lined-up runs follow the larger group when no baseline is known", () => {
    expect(comparableRunIds([A, B, C], { runs: RUNS })).toEqual({
      runIds: [B, C],
      left: [A],
    });
  });
});
