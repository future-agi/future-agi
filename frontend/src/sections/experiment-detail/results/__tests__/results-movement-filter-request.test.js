// A Worse / Better / Changed movement on one evaluator for one run goes to
// the results read as the strict `filter=` expression; the pill never goes in
// `filters=` (the read refuses a filter type it does not know).
import { describe, expect, it } from "vitest";
import { runResultsParams } from "src/api/develop/run-results";

const base = { runIds: ["run-a", "run-b"], baselineId: "run-a" };
const movement = (dir, run, metric = "m-1") => ({
  type: "movement",
  metric,
  dir,
  run,
});

describe("movement pills in the results read", () => {
  it("asks worse for one run", () => {
    const params = runResultsParams({
      ...base,
      pills: [movement("regressed", "run-b")],
    });
    expect(params.filter).toBe(
      'and(eq(run_id, "run-b"), eq(vs_baseline.m-1, "worse"))',
    );
    expect(params.filters).toBeUndefined();
  });

  it("asks better, and changed as worse or better", () => {
    expect(
      runResultsParams({ ...base, pills: [movement("improved", "run-b")] })
        .filter,
    ).toBe('and(eq(run_id, "run-b"), eq(vs_baseline.m-1, "better"))');
    expect(
      runResultsParams({ ...base, pills: [movement("changed", "run-b")] })
        .filter,
    ).toBe(
      'and(eq(run_id, "run-b"), in(vs_baseline.m-1, ["worse", "better"]))',
    );
  });

  it("leaves the run out for any candidate", () => {
    expect(
      runResultsParams({
        ...base,
        pills: [movement("regressed", "any_candidate")],
      }).filter,
    ).toBe('eq(vs_baseline.m-1, "worse")');
  });

  it("asks every movement together and keeps the other pills in filters", () => {
    const rows = { type: "rows", ids: ["e1"] };
    const params = runResultsParams({
      ...base,
      pills: [
        movement("regressed", "any_candidate", "m-1"),
        rows,
        movement("improved", "any_candidate", "m-2"),
      ],
    });
    expect(params.filter).toBe(
      'and(eq(vs_baseline.m-1, "worse"), eq(vs_baseline.m-2, "better"))',
    );
    expect(JSON.parse(params.filters)).toEqual([rows]);
  });

  it("sends no filter without a movement", () => {
    const params = runResultsParams({ ...base, pills: [] });
    expect(params.filter).toBeUndefined();
  });
});
