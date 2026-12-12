import { describe, expect, it } from "vitest";

import { volumeTitle, volumeTitleParts, volumeWindow } from "../requestVolume";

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
      since: true,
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
    expect(window.since).toBe(false);
  });
});
