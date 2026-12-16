import { describe, expect, it } from "vitest";
import { semanticCloud } from "../../conversationLayout";
import { compareBadge, nextWindow, windowLabel } from "../mapLayers";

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

  it("marks what grew by half or more, and how much Other shrank", () => {
    const topic = (extra) => ({ kind: "topic", flags: {}, ...extra });
    expect(compareBadge(topic({ size: 150, prevSize: 100 }))).toEqual({
      text: "Grew +50%",
      up: true,
    });
    expect(compareBadge(topic({ size: 140, prevSize: 100 }))).toBeNull();
    expect(
      compareBadge(topic({ kind: "other", size: 59, prevSize: 100 })),
    ).toEqual({ text: "−41%", up: false });
    // A new topic says New, not how it grew.
    expect(
      compareBadge(topic({ size: 9, prevSize: 1, flags: { new: true } })),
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
});
