import { describe, expect, it } from "vitest";
import {
  colorKeyOf,
  lastDaysWindow,
  pointsInBox,
  selectionLink,
} from "../projectorModel";
import { GRID_LINK_MAX } from "src/sections/projects/LLMTracing/InstantEval/page/askLinks";

const P = (id, x, y, extra = {}) => ({
  trace_id: id,
  x,
  y,
  cluster_id: null,
  has_issues: false,
  eval_score: null,
  ...extra,
});

const POINTS = [
  P("a", -0.9, -0.9),
  P("b", -0.5, -0.4),
  P("c", 0.2, 0.3),
  P("d", 0.8, 0.9),
];

describe("pointsInBox", () => {
  it("returns the trace ids inside the box whatever corner the drag began at", () => {
    expect(pointsInBox(POINTS, { x0: -1, y0: -1, x1: -0.3, y1: -0.3 })).toEqual(
      ["a", "b"],
    );
    expect(pointsInBox(POINTS, { x0: 1, y0: 1, x1: 0, y1: 0 })).toEqual([
      "c",
      "d",
    ]);
  });

  it("is empty for a box with no points", () => {
    expect(pointsInBox(POINTS, { x0: 0.4, y0: -1, x1: 0.6, y1: -0.5 })).toEqual(
      [],
    );
  });
});

describe("colorKeyOf", () => {
  it("colours by cluster, with unclustered traces split by issues", () => {
    expect(colorKeyOf(P("x", 0, 0, { cluster_id: "S-1" }), "cluster")).toBe(
      "S-1",
    );
    expect(colorKeyOf(P("x", 0, 0, { has_issues: true }), "cluster")).toBe(
      "Unclustered, has issues",
    );
    expect(colorKeyOf(P("x", 0, 0), "cluster")).toBe("Unclustered");
  });

  it("colours by eval score band", () => {
    expect(colorKeyOf(P("x", 0, 0, { eval_score: 0.9 }), "eval")).toBe(
      "Score ≥ 0.7",
    );
    expect(colorKeyOf(P("x", 0, 0, { eval_score: 0.5 }), "eval")).toBe(
      "Score 0.4–0.7",
    );
    expect(colorKeyOf(P("x", 0, 0, { eval_score: 0.1 }), "eval")).toBe(
      "Score < 0.4",
    );
    expect(colorKeyOf(P("x", 0, 0), "eval")).toBe("No eval score");
  });
});

describe("selectionLink", () => {
  const window = {
    start: "2026-11-01T00:00:00Z",
    end: "2026-11-08T00:00:00Z",
  };

  it("filters the Traces list to the selected trace ids", () => {
    const link = selectionLink("proj-1", ["a", "b"], window);
    const url = new URL(link, "http://x");
    expect(url.pathname).toBe("/dashboard/observe/proj-1/llm-tracing");
    expect(url.searchParams.get("tab")).toBe("traces");
    const [filter] = JSON.parse(url.searchParams.get("observeLinkFilter"));
    expect(filter).toEqual({
      column_id: "trace_id",
      filter_config: {
        filter_type: "text",
        filter_op: "in",
        filter_value: ["a", "b"],
      },
    });
  });

  it("opens the list on a date range wide enough to hold every plotted trace", () => {
    const url = new URL(selectionLink("proj-1", ["a"], window), "http://x");
    const filter = JSON.parse(url.searchParams.get("primaryTraceDateFilter"));
    expect(filter.dateOption).toBe("Custom");
    const [from, to] = filter.dateFilter.map((d) => new Date(d).getTime());
    const day = 24 * 3600 * 1000;
    // A trace embedded at the window's start can be up to 90 days older.
    expect(from).toBeLessThanOrEqual(
      new Date(window.start).getTime() - 89 * day,
    );
    expect(to).toBeGreaterThanOrEqual(new Date(window.end).getTime() - day);
  });

  it("still carries a date range when no window is given", () => {
    const url = new URL(selectionLink("proj-1", ["a"]), "http://x");
    expect(url.searchParams.get("primaryTraceDateFilter")).not.toBeNull();
  });

  it("gives no link for an empty or oversized selection", () => {
    expect(selectionLink("proj-1", [], window)).toBeNull();
    const many = Array.from({ length: GRID_LINK_MAX + 1 }, (_, i) => `t${i}`);
    expect(selectionLink("proj-1", many, window)).toBeNull();
  });
});

describe("lastDaysWindow", () => {
  it("ends on the next whole hour so reloads share the cached window", () => {
    const now = Date.parse("2026-11-19T13:20:00Z");
    expect(lastDaysWindow(7, now)).toEqual({
      start: "2026-11-12T14:00:00.000Z",
      end: "2026-11-19T14:00:00.000Z",
    });
    expect(lastDaysWindow(7, now + 60_000)).toEqual(lastDaysWindow(7, now));
  });
});
