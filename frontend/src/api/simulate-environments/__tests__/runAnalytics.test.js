import { describe, expect, it } from "vitest";

import { exportBody, mapReliability } from "../runAnalytics";

describe("mapReliability", () => {
  const reliability = () => ({
    scenarios: 4,
    consistent_pass: 1,
    flaky: 1,
    scenarios_failed: 1,
    scenarios_running: 1,
    not_scored: 1,
    scenario_pass_rate: 33.33,
    rows: [
      {
        scenario_key: "refund",
        verdict: "flaky",
        trials: [
          { trial_index: 1, outcome: "passed", call_execution_id: "c1" },
          { trial_index: 2, outcome: "error", call_execution_id: "c2" },
        ],
      },
      { scenario_key: "escalate", verdict: "not_scored", trials: [] },
    ],
  });

  it("counts the scenarios by result, with the scored ones", () => {
    const mapped = mapReliability(reliability());
    expect(mapped.scenario_result_counts).toEqual({
      passed: 1,
      flaky: 1,
      failed: 1,
      running: 1,
      not_scored: 1,
      scored: 3,
    });
    expect(mapped.scenario_pass_rate).toBe(33.33);
  });

  it("gives each row its trials' calls and the page's unscored verdict", () => {
    const [flaky, unscored] = mapReliability(reliability()).rows;
    expect(flaky.call_ids).toEqual(["c1", "c2"]);
    expect(unscored.verdict).toBe("not_evaluated");
    expect(unscored.call_ids).toEqual([]);
  });

  it("has no scenario counts from a server without them", () => {
    const { scenarios_failed: _gone, ...older } = reliability();
    expect(mapReliability(older).scenario_result_counts).toBeNull();
    expect(mapReliability(null)).toBeNull();
  });
});

describe("exportBody", () => {
  it("sends the table's search and call filters, without the scenario result", () => {
    expect(
      exportBody({
        search: "",
        filters: { goal: ["Refund"], scenario_result: ["flaky"] },
        page: 2,
      }),
    ).toEqual({ search: "", filters: { goal: ["Refund"] } });
    expect(exportBody()).toEqual({ search: "", filters: {} });
  });
});
