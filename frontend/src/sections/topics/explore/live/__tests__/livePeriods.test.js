import { describe, expect, it } from "vitest";
import { periodChoices, periodDays, reportWindow } from "../liveModel";

// The Topics time range offers the hub's presets: Today, Yesterday, Past
// 7D, Past 30D and Past 3M. Older links' Past 14D and Past 24h still read.

const NOW = Date.parse("2026-12-17T09:30:00Z");
const labels = (options) => options.map((period) => period.label);

describe("the time range presets", () => {
  it("offers Today, Yesterday, Past 7D, Past 30D and Past 3M", () => {
    const { options, chosen } = periodChoices(null);
    expect(labels(options)).toEqual([
      "Today",
      "Yesterday",
      "Past 7D",
      "Past 30D",
      "Past 3M",
    ]);
    expect(chosen.label).toBe("Past 7D");
  });

  it("keeps an older link's preset while it is the one chosen", () => {
    const { options, chosen } = periodChoices("14");
    expect(chosen.label).toBe("Past 14D");
    expect(labels(options)).toContain("Past 14D");
    expect(labels(options)).not.toContain("Past 24h");
  });

  it("shows two weeks at most where a longer range can't draw", () => {
    const { options, chosen } = periodChoices("90", true);
    expect(labels(options)).toEqual([
      "Today",
      "Yesterday",
      "Past 7D",
      "Past 14D",
    ]);
    expect(chosen.label).toBe("Past 14D");
  });

  it("falls back to Past 7D for an unknown preset", () => {
    expect(periodChoices("nonsense").chosen.label).toBe("Past 7D");
  });
});

describe("a preset's window", () => {
  it("reads Today from midnight UTC to now", () => {
    expect(reportWindow("today", NOW)).toEqual({
      start: "2026-12-17T00:00:00.000Z",
      end: "2026-12-17T09:30:00.000Z",
    });
  });

  it("reads Yesterday as the whole day before", () => {
    expect(reportWindow("yesterday", NOW)).toEqual({
      start: "2026-12-16T00:00:00.000Z",
      end: "2026-12-17T00:00:00.000Z",
    });
  });

  it("reads Past 3M as the last 90 days", () => {
    expect(reportWindow("90", NOW)).toEqual({
      start: "2026-09-18T09:30:00.000Z",
      end: "2026-12-17T09:30:00.000Z",
    });
  });

  it("counts a calendar day as one day of bars", () => {
    expect(periodDays("today")).toBe(1);
    expect(periodDays("yesterday")).toBe(1);
    expect(periodDays("30")).toBe(30);
  });
});
