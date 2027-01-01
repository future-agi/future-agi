import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  drawnVolume,
  volumeSeries,
  volumeTitle,
  volumeTitleParts,
  volumeWindow,
} from "../requestVolume";

const NOW = new Date(2026, 11, 20, 12, 0, 0);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => vi.useRealTimers());

// The strip's window reads like the From / To chips beside it, in the ruled
// event time shape: "Oct 19, 11:30 AM", no seconds or milliseconds.
describe("request volume title", () => {
  it("names a set window as the filter chips do", () => {
    const title = volumeTitle({
      start: "2026-10-19T18:30:00.000Z",
      end: "2026-10-21T00:00:00.000Z",
      granularity: "hour",
      lastDay: false,
    });
    expect(title).toMatch(
      /^Requests per hour, \w{3} \d{1,2}, \d\d:\d\d [AP]M to \w{3} \d{1,2}, \d\d:\d\d [AP]M$/,
    );
    expect(title).not.toMatch(/\.\d{3}/);
  });

  it("names the day at both ends when the window ends today", () => {
    const end = new Date();
    const start = new Date(end.getTime() - 24 * 60 * 60 * 1000);
    const title = volumeTitle({
      start: start.toISOString(),
      end: end.toISOString(),
      granularity: "hour",
    });
    expect(title.match(/[A-Z][a-z]{2} \d{1,2}, /g)).toHaveLength(2);
  });

  // The bars are the buckets the API answered with; the title names those.
  it("names the bucket size of the answer when it differs from the window's", () => {
    const window = volumeWindow(
      {
        startedAfter: "2026-10-21T06:00:00.000Z",
        startedBefore: "2026-10-21T08:00:00.000Z",
      },
      new Date("2026-10-22T08:00:00.000Z"),
    );
    expect(window.granularity).toBe("minute");
    expect(volumeTitle(window, { granularity: "hour" })).toMatch(
      /^Requests per hour, /,
    );
    expect(volumeTitleParts(window, { granularity: "day" }).text).toBe(
      "Requests per day, ",
    );
    // No answer yet: the window's own size.
    expect(volumeTitle(window)).toMatch(/^Requests per minute, /);
    expect(volumeTitle(window, {})).toMatch(/^Requests per minute, /);
  });
});

// The strip covered the last 24 hours while the table
// under it listed every request (617 rows back to Oct 20). With no time
// filter the strip covers the table's window: from the oldest request that
// matches the table's filters to now.
describe("request volume window", () => {
  const now = new Date("2026-10-22T08:00:00.000Z");

  it("with no time filter, runs from the oldest matching request to now", () => {
    const window = volumeWindow({}, now, "2026-10-20T09:38:06.404Z");
    expect(window).toMatchObject({
      start: "2026-10-20T09:38:06.404Z",
      end: "2026-10-22T08:00:00.000Z",
      granularity: "hour",
      openEnd: true,
    });
    expect(volumeTitle(window)).toMatch(
      /^Requests per hour, since \w{3} \d{1,2}, \d\d:\d\d [AP]M$/,
    );
  });

  it("buckets by day past 7 days", () => {
    const window = volumeWindow({}, now, "2026-09-01T00:00:00.000Z");
    expect(window.granularity).toBe("day");
  });

  it("follows a set start as before, the oldest request aside", () => {
    const window = volumeWindow(
      { startedAfter: "2026-10-22T06:00:00.000Z" },
      now,
      "2026-10-20T09:38:06.404Z",
    );
    expect(window.start).toBe("2026-10-22T06:00:00.000Z");
  });

  // This computer's clock can be wrong, and the page can be open for a while.
  it("names no end that was not set", () => {
    const from = { startedAfter: "2026-10-21T06:00:00.000Z" };
    expect(volumeTitle(volumeWindow(from, now))).toMatch(
      /^Requests per hour, since \w{3} \d{1,2}, \d\d:\d\d [AP]M$/,
    );
    const to = { ...from, startedBefore: "2026-10-21T20:00:00.000Z" };
    expect(volumeTitle(volumeWindow(to, now))).toMatch(/ [AP]M to \w{3} /);
  });
});

describe("the heights the bars are drawn with", () => {
  const at = (request_count, error_count, refused_count) => ({
    bucket: "2026-10-22T08:00:00Z",
    request_count,
    error_count,
    refused_count,
  });
  const heights = (points) => {
    const { ok, errors, refused } = drawnVolume(volumeSeries(points), 0.04);
    return points.map((_, i) => [ok[i].y, errors[i].y, refused[i].y]);
  };

  it("draws a small part high enough to see, in a bar of the same height", () => {
    expect(heights([at(1000, 4, 1)])).toEqual([[920, 40, 40]]);
  });

  it("draws a bar with few requests next to a very tall one", () => {
    expect(heights([at(1000, 0, 0), at(3, 1, 0)])).toEqual([
      [1000, 0, 0],
      [40, 40, 0],
    ]);
  });

  it("keeps the height of a bar that is nearly all errors", () => {
    const [busy, outage] = heights([at(1050, 0, 0), at(965, 950, 10)]);
    expect(busy).toEqual([1050, 0, 0]);
    expect(outage).toEqual([42, 881, 42]);
    expect(outage.reduce((sum, height) => sum + height, 0)).toBe(965);
  });

  it("changes nothing where every part can be seen, and draws no part of zero", () => {
    expect(heights([at(10, 2, 3), at(0, 0, 0), at(5, 5, 0)])).toEqual([
      [5, 2, 3],
      [0, 0, 0],
      [0, 5, 0],
    ]);
  });

  it("keeps the number of requests of each part", () => {
    const { ok, errors, refused } = drawnVolume(
      volumeSeries([at(1000, 4, 1)]),
      0.04,
    );
    expect([ok, errors, refused].map(([part]) => part.count)).toEqual([
      995, 4, 1,
    ]);
  });
});
