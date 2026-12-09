import { describe, expect, it } from "vitest";
import { formatTraceTimestamp } from "../format-time";

// One full form for every trace, span, eval and task time: day with year,
// 24-hour time with seconds, and the zone it was read in.
describe("formatTraceTimestamp", () => {
  it.each([
    ["UTC", "Nov 27, 2026 16:57:10 UTC"],
    ["America/New_York", "Nov 27, 2026 11:57:10 EST"],
  ])("reads the instant in %s with its zone", (timeZone, text) => {
    expect(
      formatTraceTimestamp(new Date("2026-11-27T16:57:10Z"), timeZone),
    ).toBe(text);
  });

  it("writes midnight as 00, not 24", () => {
    expect(formatTraceTimestamp(new Date("2026-11-27T00:00:05Z"), "UTC")).toBe(
      "Nov 27, 2026 00:00:05 UTC",
    );
  });
});
