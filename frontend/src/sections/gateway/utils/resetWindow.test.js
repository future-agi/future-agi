import { describe, expect, it } from "vitest";

import {
  extractQuotaWindows,
  formatAbsoluteReset,
  formatResetCountdown,
  nextUtcPeriodResetIso,
  windowTone,
} from "./resetWindow";

const NOW = Date.parse("2026-12-30T10:00:00Z"); // a Wednesday
const after = (seconds) => new Date(NOW + seconds * 1000).toISOString();

describe("formatResetCountdown", () => {
  it.each([
    [0, "Resetting now"],
    [-5, "Resetting now"],
    [42, "Resets in 42s"],
    [60, "Resets in 1m"],
    [95, "Resets in 1m 35s"],
    [3 * 3600 + 12 * 60, "Resets in 3h 12m"],
    [7200, "Resets in 2h"],
    [4 * 86400 + 6 * 3600, "Resets in 4d 6h"],
  ])("%s seconds ahead reads %s", (seconds, text) => {
    expect(formatResetCountdown(after(seconds), NOW)).toBe(text);
  });

  it("reads epoch seconds and milliseconds, and nothing from an unknown time", () => {
    expect(formatResetCountdown((NOW + 60000) / 1000, NOW)).toBe(
      "Resets in 1m",
    );
    expect(formatResetCountdown(NOW + 60000, NOW)).toBe("Resets in 1m");
    for (const unknown of [null, undefined, "", "soon", Number.NaN]) {
      expect(formatResetCountdown(unknown, NOW)).toBeNull();
      expect(formatAbsoluteReset(unknown)).toBeNull();
    }
  });
});

describe("nextUtcPeriodResetIso", () => {
  it.each([
    ["daily", "2026-12-31T00:00:00.000Z"],
    ["weekly", "2027-01-04T00:00:00.000Z"],
    ["monthly", "2027-01-01T00:00:00.000Z"],
    ["total", null],
    [undefined, null],
  ])("%s", (period, next) => {
    expect(nextUtcPeriodResetIso(period, NOW)).toBe(next);
  });

  it("goes a whole week ahead on a Monday and one day on a Sunday", () => {
    const at = (iso) => nextUtcPeriodResetIso("weekly", Date.parse(iso));
    expect(at("2026-12-28T00:00:00Z")).toBe("2027-01-04T00:00:00.000Z");
    expect(at("2027-01-03T23:59:59Z")).toBe("2027-01-04T00:00:00.000Z");
  });
});

describe("extractQuotaWindows", () => {
  it("reads the gateway's windows, whose reset is reset_at", () => {
    expect(
      extractQuotaWindows({
        windows: [
          { name: "5h", used_pct: 42.4, reset_at: after(60) },
          { name: "primary", used_pct: 250, status: "rejected" },
          null,
        ],
      }),
    ).toEqual([
      {
        id: "5h",
        label: "5h",
        usedPct: 42,
        resetsAt: after(60),
        status: "allowed",
      },
      {
        id: "primary",
        label: "Primary",
        usedPct: 100,
        resetsAt: null,
        status: "rejected",
      },
    ]);
  });

  it("falls back to the primary and secondary pair, and to none", () => {
    expect(
      extractQuotaWindows({
        primary_window: { used_pct: 5, resets_at: after(5) },
        secondary_window: { utilization_pct: 9 },
      }).map((w) => [w.label, w.usedPct, w.resetsAt]),
    ).toEqual([
      ["5h", 5, after(5)],
      ["7d", 9, null],
    ]);
    for (const none of [null, undefined, "x", {}, { windows: [] }])
      expect(extractQuotaWindows(none)).toEqual([]);
  });
});

describe("windowTone", () => {
  it("is an error near the end or when the provider says limited", () => {
    expect(windowTone({ usedPct: 10 })).toBe("success");
    expect(windowTone({ usedPct: 70 })).toBe("warning");
    expect(windowTone({ usedPct: 90 })).toBe("error");
    expect(windowTone({ usedPct: 10, status: "Rate_Limited" })).toBe("error");
  });
});
