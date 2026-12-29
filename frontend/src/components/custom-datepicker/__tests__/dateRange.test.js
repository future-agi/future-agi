import { describe, expect, it } from "vitest";
import { format } from "date-fns";
import { dateRangeText, getDateRangeDisplayEnd } from "../dateRange";

describe("a range in words", () => {
  const now = new Date(2026, 11, 27);
  it.each([
    ["2026-11-27 00:00:00", "2026-12-28 00:00:00", "27 Nov to 27 Dec"],
    ["2026-12-19 00:00:00", "2026-12-20 00:00:00", "19 Dec"],
    ["2026-12-19 00:00:00", "2026-12-19 23:59:59", "19 Dec"],
    ["2026-12-19 17:28:00", "2026-12-19 17:45:00", "19 Dec, 17:28 to 17:45"],
    ["2026-12-19 00:00:00", "2026-12-19 06:30:00", "19 Dec, 00:00 to 06:30"],
    [
      "2026-12-19 17:28:00",
      "2026-12-21 00:00:00",
      "19 Dec, 17:28 to 21 Dec, 00:00",
    ],
    [
      "2025-12-27 00:00:00",
      "2026-12-28 00:00:00",
      "27 Dec 2025 to 27 Dec 2026",
    ],
  ])("%s to %s is %s", (start, end, text) => {
    expect(dateRangeText([start, end], now)).toBe(text);
  });

  it("is nothing for what is not a range", () => {
    for (const value of [undefined, [], ["2026-12-19"], ["a", "b"]])
      expect(dateRangeText(value, now)).toBeNull();
  });
});

describe("date-only range labels", () => {
  // The remote runner must execute this suite separately with TZ=UTC,
  // TZ=Asia/Kolkata and TZ=America/Los_Angeles.
  it.each([
    [2, 8, "08/03/2026"],
    [10, 1, "01/11/2026"],
    [10, 2, "02/11/2026"],
  ])(
    "shows the selected day across timezone/DST boundaries (%s/%s)",
    (month, day, label) => {
      const range = [
        new Date(2026, month, day),
        new Date(2026, month, day + 1),
      ];
      const isoRange = range.map((date) => date.toISOString());
      const original = [...isoRange];
      expect(format(getDateRangeDisplayEnd(range), "dd/MM/yyyy")).toBe(label);
      expect(format(getDateRangeDisplayEnd(isoRange), "dd/MM/yyyy")).toBe(
        label,
      );
      expect(isoRange).toEqual(original);
      expect(range[1].getDate()).toBe(day + 1);
    },
  );

  it("does not subtract a day from inclusive-local legacy bounds", () => {
    const range = ["2026-11-01 00:00:00", "2026-11-04 00:00:00"];
    expect(
      format(getDateRangeDisplayEnd(range, "inclusive-local"), "dd/MM/yyyy"),
    ).toBe("04/11/2026");
  });

  it.each([
    ["2026-11-01 12:34:56", "2026-11-04 00:00:00"],
    ["2026-11-01 00:00:00", "2026-11-04 12:34:56"],
    ["2026-11-01 00:00:00", "2026-11-04 23:59:59"],
  ])("keeps arbitrary timestamp display dates: %s to %s", (start, end) => {
    expect(format(getDateRangeDisplayEnd([start, end]), "dd/MM/yyyy")).toBe(
      "04/11/2026",
    );
  });
});
