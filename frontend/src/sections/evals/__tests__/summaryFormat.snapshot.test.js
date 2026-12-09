import { describe, it, expect } from "vitest";
import { usdText } from "../alignment/judgeCost";
import {
  evalCostText,
  evalDateText,
  evalDateTimeText,
  EVAL_EMPTY,
  EVAL_CHART_EMPTY_TEXT,
} from "../summaryFormat";

// E737-4: one format for cost, date and empty states across eval summaries.
describe("eval summary formats", () => {
  it("snapshot", () => {
    const iso = "2026-03-07T15:08:00";
    expect({
      cost: [0, "0", 0.0041, 0.058, 1.02, null, undefined, "x"].map(
        evalCostText,
      ),
      judgeCost: [0, 1.02, null].map(usdText),
      date: [iso, null, "nope"].map(evalDateText),
      dateTime: [iso, null, "nope"].map(evalDateTimeText),
      empty: EVAL_EMPTY,
      chartEmpty: EVAL_CHART_EMPTY_TEXT,
    }).toMatchInlineSnapshot(`
      {
        "chartEmpty": "No data to show for selected period",
        "cost": [
          "$0.00",
          "$0.00",
          "$0.0041",
          "$0.058",
          "$1.02",
          "—",
          "—",
          "—",
        ],
        "date": [
          "Mar 7, 2026",
          "—",
          "—",
        ],
        "dateTime": [
          "Mar 7, 2026, 3:08 PM",
          "—",
          "—",
        ],
        "empty": "—",
        "judgeCost": [
          "$0.00",
          "$1.02",
          "—",
        ],
      }
    `);
  });
});
