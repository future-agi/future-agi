import { describe, expect, it } from "vitest";
import { eventTimeTitle, formatEventTime, formatFreshness } from "./eventTime";

// Local-time constructors keep these independent of the runner's zone.
const NOW = new Date(2026, 10, 22, 15, 0, 0);

describe("formatEventTime (ruling: absolute times for events)", () => {
  it("shows only the clock for a time today", () => {
    expect(
      formatEventTime(new Date(2026, 10, 22, 6, 41, 3), { now: NOW }),
    ).toBe("06:41 AM");
    expect(formatEventTime(new Date(2026, 10, 22, 14, 5), { now: NOW })).toBe(
      "02:05 PM",
    );
  });

  it("shows month, day and clock for another day this year", () => {
    expect(formatEventTime(new Date(2026, 10, 20, 10, 0), { now: NOW })).toBe(
      "Nov 20, 10:00 AM",
    );
  });

  it("adds the year only when it is not this year", () => {
    expect(formatEventTime(new Date(2025, 11, 31, 23, 59), { now: NOW })).toBe(
      "Dec 31, 2025, 11:59 PM",
    );
  });

  it("reads an ISO instant, never printing it raw", () => {
    const iso = new Date(2026, 10, 21, 4, 1, 3, 631).toISOString();
    const text = formatEventTime(iso, { now: NOW });
    expect(text).toBe("Nov 21, 04:01 AM");
    expect(text).not.toContain("T04");
  });

  it("returns the empty mark for a missing or unreadable value", () => {
    expect(formatEventTime(null, { now: NOW })).toBe("—");
    expect(formatEventTime("", { now: NOW })).toBe("—");
    expect(formatEventTime("not a date", { now: NOW })).toBe("—");
  });
});

describe("eventTimeTitle", () => {
  it("carries the full timestamp with the year, seconds and the zone", () => {
    const title = eventTimeTitle(new Date(2026, 10, 20, 10, 0, 12));
    expect(title).toMatch(/^Nov 20, 2026, 10:00:12 AM\s+\S+/);
  });

  it("is empty for an unreadable value", () => {
    expect(eventTimeTitle("nope")).toBe("");
  });
});

describe("formatFreshness (relative time only for freshness)", () => {
  it("reads 'Updated 12 s ago' for a fresh read", () => {
    expect(formatFreshness(NOW.getTime() - 12_000, { now: NOW })).toBe(
      "Updated 12 s ago",
    );
  });

  it("steps to minutes and hours", () => {
    expect(formatFreshness(NOW.getTime() - 5 * 60_000, { now: NOW })).toBe(
      "Updated 5 min ago",
    );
    expect(formatFreshness(NOW.getTime() - 3 * 3_600_000, { now: NOW })).toBe(
      "Updated 3 h ago",
    );
  });
});
