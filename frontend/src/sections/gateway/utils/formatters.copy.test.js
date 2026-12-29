import { describe, expect, it } from "vitest";
import { formatDuration } from "./formatters";
import { formatEventRange } from "./eventTime";

describe("formatDuration (g24c words)", () => {
  it("keeps short latencies and turns long spans into h m s", () => {
    expect(formatDuration(850)).toBe("850 ms");
    expect(formatDuration(1500)).toBe("1.50 s");
    expect(formatDuration(173580300)).toBe("48 h 13 m");
    expect(formatDuration(173580300)).not.toMatch(/173580/);
    expect(formatDuration(173000)).toBe("2 m 53 s");
    expect(formatDuration(3_600_000)).toBe("1 h 0 m");
    expect(formatDuration(86_640_000)).toBe("24 h 4 m");
    expect(formatDuration(null)).toBe("—");
  });
});

describe("formatEventRange (g24c words)", () => {
  it("reads as text with no ISO string", () => {
    const now = new Date(2026, 10, 24, 12).getTime();
    const out = formatEventRange(
      new Date(2026, 10, 23, 9, 7).toISOString(),
      new Date(2026, 10, 24, 9, 7).toISOString(),
      { now },
    );
    expect(out).toBe("Nov 23, 09:07 AM to Nov 24, 09:07 AM");
    expect(formatEventRange("x", "y")).toBe("");
  });
});
