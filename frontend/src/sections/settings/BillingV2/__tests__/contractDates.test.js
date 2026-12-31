import { describe, expect, it } from "vitest";
import { formatUtcRange, formatUtcShortMonth } from "../contractDates";

describe("a range of days", () => {
  it.each([
    ["2026-12-01", "2026-12-31", "Dec 1 – 31, 2026"],
    ["2026-10-05", "2026-11-01", "Oct 5 – Nov 1, 2026"],
    ["2026-12-29", "2027-01-01", "Dec 29, 2026 – Jan 1, 2027"],
    ["2026-12-29", "2026-12-29", "Dec 29, 2026"],
    ["2026-12-29", null, "Dec 29, 2026"],
    [null, "2026-12-29", "Dec 29, 2026"],
    ["2026-12-29T23:59:59Z", "not a day", "Dec 29, 2026"],
    [null, undefined, null],
  ])("from %s to %s is %s", (start, end, text) => {
    expect(formatUtcRange(start, end)).toBe(text);
  });
});

it.each([
  ["2026-12", "Dec 2026"],
  ["2027-01-31", "Jan 2027"],
  ["", null],
])("the month of %s is %s", (value, text) => {
  expect(formatUtcShortMonth(value)).toBe(text);
});
