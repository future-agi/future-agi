import { describe, it, expect } from "vitest";

import { trialsOf } from "../trialsOf";

describe("trialsOf", () => {
  it("lists every trial a scenario row carries, even ones on no loaded row", () => {
    const scenarioRow = {
      id: "c1",
      trials: [
        { trialIndex: 1, callId: "c1", outcome: "passed" },
        { trialIndex: 2, callId: "c2", outcome: "inconclusive" },
      ],
    };
    const expected = [
      { id: "c1", trialIndex: 1, status: "passed" },
      { id: "c2", trialIndex: 2, status: "unmeasured" },
    ];
    expect(trialsOf([scenarioRow], scenarioRow)).toEqual(expected);
    // Trial 2, opened by id, finds its siblings on the scenario row.
    expect(trialsOf([scenarioRow], { id: "c2" })).toEqual(expected);
  });
});
