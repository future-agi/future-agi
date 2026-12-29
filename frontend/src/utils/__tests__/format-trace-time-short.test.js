import { describe, expect, it } from "vitest";
import { formatTraceTimeShort } from "../format-time";

// The short form fits a narrow table cell: day and time, no year and no zone.
// The full form (formatTraceTimestamp) goes in the cell's tooltip.
describe("formatTraceTimeShort", () => {
  it.each([
    ["UTC", "Nov 24, 05:38:14"],
    ["Asia/Kolkata", "Nov 24, 11:08:14"],
    ["America/Los_Angeles", "Nov 23, 21:38:14"],
  ])("reads the instant in %s", (timeZone, text) => {
    expect(
      formatTraceTimeShort(new Date("2026-11-24T05:38:14Z"), timeZone),
    ).toBe(text);
  });

  it("writes midnight as 00, not 24", () => {
    expect(formatTraceTimeShort(new Date("2026-11-24T00:00:05Z"), "UTC")).toBe(
      "Nov 24, 00:00:05",
    );
  });
});
