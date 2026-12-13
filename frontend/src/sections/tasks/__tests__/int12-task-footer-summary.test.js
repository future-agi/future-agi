import { describe, expect, it } from "vitest";
import { taskFooterSummary } from "../components/taskFooterSummary";

describe("Footer summary wording", () => {
  it("names a group pick as a cap", () => {
    expect(
      taskFooterSummary({
        evalsDetails: [{}, {}],
        samplingPolicy: {
          mode: "closed",
          sampling_unit: "session",
          default: { target_n: 100 },
        },
        rowType: "spans",
        runType: "historical",
      }),
    ).toBe("2 evaluations · up to 100 conversations · past data");
  });
});
