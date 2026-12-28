import { describe, expect, it } from "vitest";
import { layoutClusters, semanticCloud } from "../../conversationLayout";
import {
  compareBadge,
  nextWindow,
  windowDates,
  windowLabel,
  windowRange,
} from "../mapLayers";

// Nov 18 to Dec 1.
const day = (i) => new Date(Date.UTC(2026, 10, 18 + i)).toISOString();
const days = Array.from({ length: 14 }, (_, i) => day(i).slice(0, 10));

describe("the map's window of days", () => {
  it("names a window and steps Play a day at a time to the last week", () => {
    expect(windowLabel(days, 7, 7)).toBe("Nov 25 – Dec 1");
    expect(windowLabel(days, 0, 14)).toBe("Nov 18 – Dec 1");
    expect(nextWindow(0, 14)).toBe(1);
    expect(nextWindow(6, 14)).toBe(7);
    expect(nextWindow(7, 14)).toBeNull();
  });

  // A week that ended today at noon read "Dec 16 – Dec 22" with today's
  // sessions in it: its last day is named by the date it starts on.
  it("names a window by every date it touches", () => {
    const noon = "2026-11-18T12:00:00+00:00";
    expect(windowLabel(days, 7, 7, noon)).toBe("Nov 25 – Dec 2");
    expect(windowDates(days, 6, 7, noon)).toEqual(["Nov 24", "Dec 1"]);
    // Whole days from midnight touch their own dates only.
    const midnight = "2026-11-18T00:00:00+00:00";
    expect(windowLabel(days, 7, 7, midnight)).toBe("Nov 25 – Dec 1");
    expect(windowLabel(days, 7, 20, midnight)).toBe("Nov 25 – Dec 1");
  });

  it("dates a window back from when the map ends", () => {
    const end = "2026-12-02T12:00:00.000Z";
    expect(windowRange(14, 7, 7, end)).toEqual({
      start: "2026-11-25T12:00:00.000Z",
      end,
    });
    expect(windowRange(14, 0, 7, end)).toEqual({
      start: "2026-11-18T12:00:00.000Z",
      end: "2026-11-25T12:00:00.000Z",
    });
    expect(windowRange(14, 7, 7, undefined)).toBeNull();
  });

  // The server sets a group against the others, as the list's Grew chip.
  it("says a group grew where the server says so", () => {
    const badge = (size, prevSize, grew) =>
      compareBadge({ kind: "topic", flags: { grew }, size, prevSize });
    expect(badge(130, 100, true)).toEqual({ text: "Grew +30%", up: true });
    // Up 90% while all sessions rose 65%: no larger a part of them.
    expect(badge(131, 69, false)).toBeNull();
    // Never beside a count that fell.
    expect(badge(90, 100, true)).toBeNull();
  });

  it("marks what grew, and how much Other shrank", () => {
    const topic = (extra) => ({ kind: "topic", flags: {}, ...extra });
    expect(
      compareBadge(topic({ kind: "other", size: 59, prevSize: 100 })),
    ).toEqual({ text: "−41%", up: false });
    // A new topic says New, not how it grew.
    expect(
      compareBadge(topic({ size: 9, prevSize: 1, flags: { new: true } })),
    ).toBeNull();
    // More than in a part of last week is no growth.
    expect(
      compareBadge(
        topic({ size: 84, prevSize: 36, flags: { part_before: true } }),
      ),
    ).toBeNull();
  });

  it("keeps both weeks' dots, counting the first window, filtered apart", () => {
    const dot = (id, day, extra = {}) => ({
      id,
      cluster_id: "c",
      x: 1,
      y: 1,
      z: 0,
      day,
      ...extra,
    });
    const model = semanticCloud(
      {
        meta: { days },
        clusters: [{ id: "c", topic_id: "c", name: "Refunds" }],
        points: [
          dot("old", 2),
          dot("new", 12),
          dot("left-out", 12, { matches: false }),
        ],
      },
      7,
    );
    expect(model.days).toHaveLength(14);
    expect(model.window).toBe(7);
    expect(model.groups[0].points.map((p) => p.id)).toEqual(["old", "new"]);
    // Only this week's dot counts, and the filtered one is kept apart.
    expect(model.total).toBe(1);
    expect(model.faded.get("c").map((p) => p.id)).toEqual(["left-out"]);
  });

  // Islands follow their size: one of 1,180 sessions is never drawn
  // smaller than one of 860, however their few dots spread.
  it("draws a suggestion's island as big as its share, on the groups' scale", () => {
    const dots = (cluster, n, spread, cx) =>
      Array.from({ length: n }, (_, i) => ({
        id: `${cluster}-${i}`,
        cluster_id: cluster,
        x: cx + (i % 2 ? spread : -spread),
        y: i % 3 ? spread : -spread,
        z: 0,
        day: 12,
      }));
    const model = semanticCloud(
      {
        meta: { days },
        clusters: [
          { id: "t", topic_id: "t", kind: "topic", radius: 2 },
          { id: "sug:a", kind: "emerging", radius: 0.6 },
          { id: "sug:b", kind: "emerging", radius: 0.5 },
        ],
        points: [
          ...dots("t", 20, 2, 0),
          ...dots("sug:a", 4, 0.1, 8),
          ...dots("sug:b", 4, 0.9, -8),
        ],
      },
      7,
    );
    const laid = layoutClusters(model.groups, 800, 500);
    const radius = (id) => laid.find((g) => g.topic.id === id).radius;
    expect(radius("sug:a")).toBeGreaterThan(radius("sug:b"));
    expect(radius("sug:a") / radius("sug:b")).toBeCloseTo(0.6 / 0.5, 5);
  });
});
