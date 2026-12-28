import { afterEach, describe, it, expect, vi } from "vitest";
import {
  getDateRange,
  resolveGlobalDateRange,
  buildTimeRangePayload,
  resolveInitialTimeRange,
  toTimeRangePayload,
  dashboardCustomDates,
  dashboardDisplayDates,
  dashboardTimeSearch,
  parseDashboardInstant,
  DEFAULT_DATE_PRESET,
} from "../dashboardDateRange";

const NOW = new Date("2026-06-15T10:30:00.000Z");
const DAY = 24 * 60 * 60 * 1000;

describe("getDateRange", () => {
  it("returns null for falsy / unknown / custom presets", () => {
    expect(getDateRange(null, NOW)).toBeNull();
    expect(getDateRange(undefined, NOW)).toBeNull();
    expect(getDateRange("", NOW)).toBeNull();
    expect(getDateRange("custom", NOW)).toBeNull();
    expect(getDateRange("nonsense", NOW)).toBeNull();
  });

  it("today → from local midnight to now", () => {
    const expStart = new Date(NOW);
    expStart.setHours(0, 0, 0, 0);
    expect(getDateRange("today", NOW)).toEqual({
      start: expStart.toISOString(),
      end: NOW.toISOString(),
    });
  });

  it("yesterday → full previous local day (00:00 → 23:59:59.999999)", () => {
    const expStart = new Date(NOW);
    expStart.setDate(expStart.getDate() - 1);
    expStart.setHours(0, 0, 0, 0);
    const expEnd = new Date(NOW);
    expEnd.setDate(expEnd.getDate() - 1);
    expEnd.setHours(23, 59, 59, 999);
    expect(getDateRange("yesterday", NOW)).toEqual({
      start: expStart.toISOString(),
      end: expEnd.toISOString().replace(/Z$/, "999Z"),
    });
  });

  // The same table the backend calendar-day tests use:
  // [now, zone, today start, yesterday start, yesterday end].
  describe.each([
    [
      "2026-01-15T01:00:00.000Z",
      "America/Los_Angeles",
      "2026-01-14T08:00:00.000Z",
      "2026-01-13T08:00:00.000Z",
      "2026-01-14T07:59:59.999999Z",
    ],
    [
      "2026-03-09T12:00:00.000Z",
      "America/New_York",
      "2026-03-09T04:00:00.000Z",
      "2026-03-08T05:00:00.000Z",
      "2026-03-09T03:59:59.999999Z",
    ],
    [
      "2026-11-02T12:00:00.000Z",
      "America/New_York",
      "2026-11-02T05:00:00.000Z",
      "2026-11-01T04:00:00.000Z",
      "2026-11-02T04:59:59.999999Z",
    ],
    [
      "2026-01-15T20:00:00.000Z",
      "Asia/Kolkata",
      "2026-01-15T18:30:00.000Z",
      "2026-01-14T18:30:00.000Z",
      "2026-01-15T18:29:59.999999Z",
    ],
  ])(
    "local calendar day at %s in %s",
    (now, zone, todayStart, yesterdayStart, yesterdayEnd) => {
      afterEach(() => vi.unstubAllEnvs());

      it("today runs from local midnight to now", () => {
        vi.stubEnv("TZ", zone);
        expect(getDateRange("today", new Date(now))).toEqual({
          start: todayStart,
          end: now,
        });
      });

      it("yesterday is the whole previous local day", () => {
        vi.stubEnv("TZ", zone);
        expect(getDateRange("yesterday", new Date(now))).toEqual({
          start: yesterdayStart,
          end: yesterdayEnd,
        });
      });
    },
  );

  it("30m → exactly 30 minutes before now, ending now", () => {
    const r = getDateRange("30m", NOW);
    expect(r.end).toBe(NOW.toISOString());
    expect(NOW.getTime() - new Date(r.start).getTime()).toBe(30 * 60 * 1000);
  });

  it("6h → exactly 6 hours before now, ending now", () => {
    const r = getDateRange("6h", NOW);
    expect(r.end).toBe(NOW.toISOString());
    expect(NOW.getTime() - new Date(r.start).getTime()).toBe(
      6 * 60 * 60 * 1000,
    );
  });

  it("7D → exactly 7 days before now, ending now", () => {
    const r = getDateRange("7D", NOW);
    expect(r.end).toBe(NOW.toISOString());
    expect(NOW.getTime() - new Date(r.start).getTime()).toBe(7 * DAY);
  });

  it("30D → exactly 30 days before now, ending now", () => {
    const r = getDateRange("30D", NOW);
    expect(r.end).toBe(NOW.toISOString());
    expect(NOW.getTime() - new Date(r.start).getTime()).toBe(30 * DAY);
  });

  describe.each(["2026-03-08T07:15:00Z", "2026-11-01T06:15:00Z"])(
    "across the New York daylight saving change at %s",
    (instant) => {
      afterEach(() => vi.unstubAllEnvs());

      it.each([
        ["30m", 30 * 60 * 1000],
        ["6h", 6 * 60 * 60 * 1000],
        ["7D", 7 * DAY],
        ["30D", 30 * DAY],
        ["3M", 90 * DAY],
        ["6M", 180 * DAY],
        ["12M", 365 * DAY],
      ])("keeps the full %s duration", (preset, duration) => {
        vi.stubEnv("TZ", "America/New_York");
        const end = new Date(instant);
        const start = new Date(end.getTime() - duration);
        if (duration <= 30 * DAY) {
          expect(start.getTimezoneOffset()).not.toBe(end.getTimezoneOffset());
        }
        expect(getDateRange(preset, end)).toEqual({
          start: start.toISOString(),
          end: end.toISOString(),
        });
      });
    },
  );

  it.each([
    ["3M", 90],
    ["6M", 180],
    ["12M", 365],
  ])("%s → exactly %i days before now, ending now", (preset, days) => {
    const r = getDateRange(preset, NOW);
    expect(r.end).toBe(NOW.toISOString());
    expect(NOW.getTime() - new Date(r.start).getTime()).toBe(days * DAY);
  });

  it("3M/6M/12M use fixed day counts rather than variable calendar months", () => {
    const dec23 = new Date("2026-12-23T12:00:00.000Z");
    expect(getDateRange("3M", dec23)).toEqual({
      start: "2026-09-24T12:00:00.000Z",
      end: "2026-12-23T12:00:00.000Z",
    });
    expect(getDateRange("6M", dec23)).toEqual({
      start: "2026-06-26T12:00:00.000Z",
      end: "2026-12-23T12:00:00.000Z",
    });
    expect(getDateRange("12M", dec23)).toEqual({
      start: "2025-12-23T12:00:00.000Z",
      end: "2026-12-23T12:00:00.000Z",
    });
    const leapYearDec23 = new Date("2024-12-23T12:00:00.000Z");
    expect(getDateRange("12M", leapYearDec23)).toEqual({
      start: "2023-12-24T12:00:00.000Z",
      end: "2024-12-23T12:00:00.000Z",
    });
  });

  it("does not mutate the reference date", () => {
    const ref = new Date(NOW);
    getDateRange("yesterday", ref);
    expect(ref.toISOString()).toBe(NOW.toISOString());
  });

  it("every preset returns start strictly before end", () => {
    for (const p of [
      "30m",
      "6h",
      "today",
      "yesterday",
      "7D",
      "30D",
      "3M",
      "6M",
      "12M",
    ]) {
      const r = getDateRange(p, NOW);
      expect(new Date(r.start).getTime()).toBeLessThan(
        new Date(r.end).getTime(),
      );
    }
  });
});

describe("resolveGlobalDateRange", () => {
  it("null preset (Default) → null", () => {
    expect(resolveGlobalDateRange(null, null, NOW)).toBeNull();
  });

  it("custom with both ends → ISO start/end from the picked dates", () => {
    const start = new Date("2026-03-26T00:00:00.000Z");
    const end = new Date("2026-04-29T00:00:00.000Z");
    expect(resolveGlobalDateRange("custom", [start, end], NOW)).toEqual({
      start: start.toISOString(),
      end: end.toISOString(),
    });
  });

  it("custom with a missing / incomplete range → null", () => {
    const d = new Date("2026-03-26T00:00:00.000Z");
    expect(resolveGlobalDateRange("custom", null, NOW)).toBeNull();
    expect(resolveGlobalDateRange("custom", [], NOW)).toBeNull();
    expect(resolveGlobalDateRange("custom", [d, null], NOW)).toBeNull();
    expect(resolveGlobalDateRange("custom", [null, d], NOW)).toBeNull();
  });

  it("a preset delegates to getDateRange", () => {
    expect(resolveGlobalDateRange("30D", null, NOW)).toEqual(
      getDateRange("30D", NOW),
    );
  });

  it("preset takes precedence; customDateRange is ignored unless preset is 'custom'", () => {
    const d = new Date("2020-01-01T00:00:00.000Z");
    expect(resolveGlobalDateRange("7D", [d, d], NOW)).toEqual(
      getDateRange("7D", NOW),
    );
  });

  it("custom with a malformed date → null (no Invalid Date crash)", () => {
    const good = new Date("2026-03-26T00:00:00.000Z");
    expect(
      resolveGlobalDateRange("custom", [good, new Date("nope")], NOW),
    ).toBeNull();
  });

  it("custom with an empty or reversed range → null, not a default window", () => {
    const later = new Date(NOW.getTime() + DAY);
    expect(resolveGlobalDateRange("custom", [NOW, NOW], NOW)).toBeNull();
    expect(resolveGlobalDateRange("custom", [later, NOW], NOW)).toBeNull();
  });

  it("custom string bounds pass through unchanged, microseconds included", () => {
    const start = "2026-03-26T00:00:00.000001Z";
    const end = "2026-03-26T00:00:00.000002Z";
    expect(resolveGlobalDateRange("custom", [start, end], NOW)).toEqual({
      start,
      end,
    });
  });
});

describe("buildTimeRangePayload", () => {
  it("custom range with valid dates → { custom_start, custom_end }", () => {
    const start = new Date("2026-03-26T00:00:00.000Z");
    const end = new Date("2026-04-29T00:00:00.000Z");
    expect(buildTimeRangePayload("custom", [start, end])).toEqual({
      custom_start: start.toISOString(),
      custom_end: end.toISOString(),
    });
  });

  it("a contract preset → { preset }", () => {
    expect(buildTimeRangePayload("7D")).toEqual({ preset: "7D" });
  });

  it.each([
    ["no range", null],
    ["a malformed end", [NOW, new Date("nope")]],
    ["an empty range", [NOW, NOW]],
    ["an end before the start", [NOW, new Date(NOW.getTime() - DAY)]],
  ])("custom with %s → null, never a substituted preset", (_, range) => {
    // null blocks the request; a preset would silently widen the scope.
    const payload = buildTimeRangePayload("custom", range);
    expect(payload).toBeNull();
    expect(resolveGlobalDateRange("custom", range, NOW)).toBeNull();
  });

  it("custom wire bounds are sent exactly as held", () => {
    const range = ["2026-03-26T00:00:00.123456Z", "2026-04-29T00:00:00Z"];
    expect(buildTimeRangePayload("custom", range)).toEqual({
      custom_start: "2026-03-26T00:00:00.123456Z",
      custom_end: "2026-04-29T00:00:00Z",
    });
  });

  it("an off-contract preset → normalized to the default (no off-enum value ships)", () => {
    expect(buildTimeRangePayload("not-a-preset")).toEqual({
      preset: DEFAULT_DATE_PRESET,
    });
  });
});

describe("resolveInitialTimeRange", () => {
  it("saved custom range (no url preset) → custom state keeping the saved strings", () => {
    const saved = {
      custom_start: "2026-03-26T00:00:00.123456Z",
      custom_end: "2026-04-29T00:00:00Z",
    };
    const initial = resolveInitialTimeRange(saved, null);
    expect(initial.timePreset).toBe("custom");
    // No Date round trip: the saved bounds are kept until new dates are picked.
    expect(initial.customDateRange).toStrictEqual([
      "2026-03-26T00:00:00.123456Z",
      "2026-04-29T00:00:00Z",
    ]);
  });

  it("a custom link from the dashboard wins over the saved range", () => {
    const linked = ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"];
    const initial = resolveInitialTimeRange({ preset: "7D" }, "custom", linked);
    expect(initial).toEqual({ timePreset: "custom", customDateRange: linked });
  });

  it("url preset overrides a saved custom range", () => {
    const saved = {
      custom_start: "2026-03-26T00:00:00.000Z",
      custom_end: "2026-04-29T00:00:00.000Z",
    };
    expect(resolveInitialTimeRange(saved, "7D")).toEqual({
      timePreset: "7D",
      customDateRange: null,
    });
  });

  it("saved preset (no custom) → preset UI state", () => {
    expect(resolveInitialTimeRange({ preset: "3M" }, null)).toEqual({
      timePreset: "3M",
      customDateRange: null,
    });
  });

  it("nothing saved → default preset", () => {
    expect(resolveInitialTimeRange(null, null)).toEqual({
      timePreset: DEFAULT_DATE_PRESET,
      customDateRange: null,
    });
  });

  it.each([
    ["malformed", { custom_start: "garbage", custom_end: "also-garbage" }],
    ["half-saved", { custom_start: "2026-03-26T00:00:00Z" }],
  ])(
    "%s saved custom range → still custom with no range, so the scope never silently changes",
    (_, saved) => {
      const initial = resolveInitialTimeRange(saved, null);
      expect(initial).toEqual({ timePreset: "custom", customDateRange: null });
    },
  );
});

describe("dashboard ↔ widget editor links", () => {
  it("round-trips exact custom bounds, microseconds included", () => {
    const range = ["2026-01-01T00:00:00.123456Z", "2026-01-02T00:00:00Z"];
    const params = new URLSearchParams(dashboardTimeSearch("custom", range));
    expect([...params.keys()]).toEqual([
      "timePreset",
      "custom_start",
      "custom_end",
    ]);
    expect(params.get("timePreset")).toBe("custom");
    expect(dashboardCustomDates(params)).toEqual(range);
  });

  it("carries a preset alone, and nothing for Default", () => {
    const tomorrow = new Date(NOW.getTime() + DAY);
    expect(dashboardTimeSearch("30D", [NOW, tomorrow])).toBe("?timePreset=30D");
    expect(dashboardTimeSearch(null, [NOW, tomorrow])).toBe("");
    expect(dashboardTimeSearch(undefined, null)).toBe("");
  });

  it("leaves out custom bounds that are missing or describe an empty range", () => {
    expect(dashboardTimeSearch("custom", null)).toBe("?timePreset=custom");
    expect(dashboardTimeSearch("custom", [NOW, NOW])).toBe(
      "?timePreset=custom",
    );
  });

  it("reads bounds only from a custom link with a valid nonempty range", () => {
    const start = NOW.toISOString();
    const end = new Date(NOW.getTime() + DAY).toISOString();
    const read = (query) => dashboardCustomDates(new URLSearchParams(query));
    const custom = { timePreset: "custom", custom_start: start };
    expect(read({ ...custom, custom_end: end })).toEqual([start, end]);
    expect(read({ ...custom, custom_end: end, timePreset: "7D" })).toBeNull();
    expect(read(custom)).toBeNull();
    expect(read({ ...custom, custom_end: start })).toBeNull();
  });
});

describe("dashboardDisplayDates", () => {
  it("rounds a sub-millisecond end up so a nonempty range stays nonempty", () => {
    const dates = dashboardDisplayDates([
      "2026-01-01T00:00:00.000100Z",
      "2026-01-01T00:00:00.000200Z",
    ]);
    expect(dates.map((date) => date.toISOString())).toEqual([
      "2026-01-01T00:00:00.000Z",
      "2026-01-01T00:00:00.001Z",
    ]);
  });

  it("gives whole-millisecond bounds back as the same instants", () => {
    const end = new Date(NOW.getTime() + DAY);
    const dates = dashboardDisplayDates([NOW.toISOString(), end]);
    expect(dates.map((date) => date.getTime())).toEqual([
      NOW.getTime(),
      end.getTime(),
    ]);
  });

  it("returns null for a missing, incomplete or malformed range", () => {
    expect(dashboardDisplayDates(null)).toBeNull();
    expect(dashboardDisplayDates([NOW, null])).toBeNull();
    expect(dashboardDisplayDates(["garbage", NOW])).toBeNull();
  });
});

describe("parseDashboardInstant", () => {
  it("keeps a wire string verbatim with its microseconds", () => {
    const parsed = parseDashboardInstant("2026-01-01T00:00:00.000123Z");
    expect(parsed.wire).toBe("2026-01-01T00:00:00.000123Z");
    expect(parsed.date.toISOString()).toBe("2026-01-01T00:00:00.000Z");
    expect(parsed.micros % 1000n).toBe(123n);
  });

  it("sends a Date or epoch milliseconds back as ISO", () => {
    expect(parseDashboardInstant(NOW).wire).toBe(NOW.toISOString());
    expect(parseDashboardInstant(NOW.getTime()).wire).toBe(NOW.toISOString());
  });

  it("returns null for values that are not instants", () => {
    expect(parseDashboardInstant(null)).toBeNull();
    expect(parseDashboardInstant("nope")).toBeNull();
    expect(parseDashboardInstant(new Date("nope"))).toBeNull();
  });
});

describe("toTimeRangePayload", () => {
  it("maps { start, end } → { custom_start, custom_end }", () => {
    expect(
      toTimeRangePayload({
        start: "2026-01-01T00:00:00.000Z",
        end: "2026-02-01T00:00:00.000Z",
      }),
    ).toEqual({
      custom_start: "2026-01-01T00:00:00.000Z",
      custom_end: "2026-02-01T00:00:00.000Z",
    });
  });

  it("null / incomplete range → null", () => {
    expect(toTimeRangePayload(null)).toBeNull();
    expect(toTimeRangePayload({ start: "x" })).toBeNull();
    expect(toTimeRangePayload({ end: "x" })).toBeNull();
  });
});
