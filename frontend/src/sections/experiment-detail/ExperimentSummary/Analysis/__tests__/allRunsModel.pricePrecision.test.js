// Price precision: the All runs table shows a price in two significant
// digits, never the stored decimal's every digit.
import { describe, expect, it } from "vitest";
import { costText } from "../allRunsModel";
import { opsSummary } from "../sectionSummaries";
import { fmtPrice } from "../summaryFormat";

describe("price precision", () => {
  it("reads a tiny price per task in two significant digits", () => {
    const run = {
      label: "#2",
      cost_per_row: 0.000421052631579,
      cost_total: 0.0126315789473684,
    };
    expect(costText(run).text).toBe("$0.00042");
    expect(costText(run).tip).not.toMatch(/0\.000421052/);
    expect(opsSummary({ runs: [run] })).toBe("#2 cheapest $0.00042 per task");
  });

  it("reads ordinary prices in two significant digits, cents from $1 up", () => {
    expect([0.04, 0.011, 0.21, 0.5, 3.2, 0, null].map(fmtPrice)).toEqual([
      "$0.040",
      "$0.011",
      "$0.21",
      "$0.50",
      "$3.20",
      "$0.00",
      "—",
    ]);
  });
});
