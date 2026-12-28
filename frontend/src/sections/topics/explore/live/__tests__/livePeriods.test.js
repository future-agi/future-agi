import { afterEach, describe, expect, it, vi } from "vitest";
import { periodOfWindow } from "src/sections/insights-hub/insightsHubLinks";
import {
  PERIODS,
  addressedPeriod,
  currentWindow,
  periodChoices,
  periodDays,
  reportWindow,
  shortenedNote,
} from "../liveModel";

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

  it("says when a view shortened a longer range, never silently", () => {
    const { chosen, shortened } = periodChoices("30", true);
    expect(chosen.label).toBe("Past 14D");
    expect(shortened.label).toBe("Past 30D");
    expect(shortenedNote(shortened, chosen)).toBe(
      "This view shows Past 14D at most. Past 30D stays chosen for the other views.",
    );
    // Nothing shortened, nothing said.
    expect(periodChoices("30").shortened).toBeNull();
    expect(periodChoices("7", true).shortened).toBeNull();
    expect(periodChoices("nonsense", true).shortened).toBeNull();
    expect(shortenedNote(null, chosen)).toBeNull();
  });
});

describe("the dates an address names", () => {
  const read = (search, short) =>
    addressedPeriod(new URLSearchParams(search), short);

  it("are the range, unless it names a preset or the server can't read them", () => {
    expect(read("start=2026-12-16&end=2026-12-19")).toEqual({
      id: "custom",
      // The range ends as Dec 19 begins, which is not read any more.
      label: "Dec 16 – Dec 18",
      disabled: true,
      days: 3,
      window: {
        start: "2026-12-16T00:00:00.000Z",
        end: "2026-12-19T00:00:00.000Z",
      },
      note: null,
    });
    expect(read("days=30&start=2026-12-16&end=2026-12-19")).toBeNull();
    expect(read("start=2026-12-19&end=2026-12-16")).toBeNull();
    expect(read("start=2026-12-16")).toBeNull();
    expect(read("start=2026-01-01&end=2026-12-19")).toBeNull();
    // One day alone, and one that is read up to an hour of it.
    expect(read("start=2026-12-18&end=2026-12-19").label).toBe("Dec 18");
    const until = "start=2026-12-16&end=2026-12-19T09:00:00Z";
    expect(read(until).label).toBe("Dec 16 – Dec 19");
  });

  it("are their last two weeks on a view that draws no more, which it says", () => {
    const period = read("start=2026-11-19&end=2026-12-19", true);
    expect(period.window.start).toBe("2026-12-05T00:00:00.000Z");
    expect(period.note).toBe(
      "This view shows two weeks at most. Nov 19 – Dec 18 stays chosen for the other views.",
    );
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

  describe("in the last hour of the day", () => {
    afterEach(() => vi.useRealTimers());
    const windowAt = (now, days) => {
      vi.useFakeTimers({ now: Date.parse(now) });
      const { start, end } = reportWindow(days, currentWindow());
      return [start, end, periodOfWindow(start, end)];
    };

    it("still reads the day it is as Today, and the day before as Yesterday", () => {
      const now = "2026-12-26T23:30:00Z";
      expect(windowAt(now, "today")).toEqual([
        "2026-12-26T00:00:00.000Z",
        "2026-12-27T00:00:00.000Z",
        "today",
      ]);
      expect(windowAt(now, "yesterday")).toEqual([
        "2026-12-25T00:00:00.000Z",
        "2026-12-26T00:00:00.000Z",
        "yesterday",
      ]);
    });

    it("goes on to the next day once it has begun", () => {
      const now = "2026-12-27T00:00:01Z";
      expect(windowAt(now, "today")).toEqual([
        "2026-12-27T00:00:00.000Z",
        "2026-12-27T01:00:00.000Z",
        "today",
      ]);
      expect(windowAt(now, "yesterday")).toEqual([
        "2026-12-26T00:00:00.000Z",
        "2026-12-27T00:00:00.000Z",
        "yesterday",
      ]);
    });
  });

  it("reads Past 3M as the last 90 days", () => {
    expect(reportWindow("90", NOW)).toEqual({
      start: "2026-09-18T09:30:00.000Z",
      end: "2026-12-17T09:30:00.000Z",
    });
  });

  const periodAt = ({ start, end }, now) => periodOfWindow(start, end, now);

  it("names a window by its preset, Yesterday before Past 24h", () => {
    for (const { id } of PERIODS)
      expect(periodAt(reportWindow(id, NOW), NOW)).toBe(id);
    const { end } = reportWindow("14", NOW);
    expect(periodAt({ start: "2026-11-20T00:00:00Z", end }, NOW)).toBeNull();
    expect(periodAt({ start: null, end }, NOW)).toBeNull();
  });

  it("names no window that has ended since", () => {
    const later = NOW + 2 * 86400000;
    for (const { id } of PERIODS)
      expect(periodAt(reportWindow(id, NOW), later)).toBeNull();
  });

  it("still names the window of a page left open: a day for days, an hour for Past 24h", () => {
    const end = Date.parse("2026-12-17T10:00:00Z");
    for (const id of ["7", "14", "30", "90"]) {
      const days = reportWindow(id, end);
      expect(periodAt(days, NOW)).toBe(id);
      expect(periodAt(days, Date.parse("2026-12-17T11:05:00Z"))).toBe(id);
      expect(periodAt(days, Date.parse("2026-12-18T09:59:00Z"))).toBe(id);
      expect(periodAt(days, Date.parse("2026-12-18T10:00:00Z"))).toBeNull();
    }
    const day = reportWindow("1", end);
    expect(periodAt(day, Date.parse("2026-12-17T10:59:00Z"))).toBe("1");
    expect(periodAt(day, Date.parse("2026-12-17T11:00:00Z"))).toBeNull();
  });

  it("counts a calendar day as one day of bars", () => {
    expect(periodDays("today")).toBe(1);
    expect(periodDays("yesterday")).toBe(1);
    expect(periodDays("30")).toBe(30);
  });
});
