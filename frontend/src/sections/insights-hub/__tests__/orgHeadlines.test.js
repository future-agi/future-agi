import { describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ overview: vi.fn(() => ({ data: undefined })) }));
vi.mock("src/sections/topics/explore/live/customize/customizeApi", () => ({
  useOrgOverview: (...args) => h.overview(...args),
}));

import {
  headlineText,
  headlineWindow,
  headlinesFrom,
  useOrgHeadlines,
} from "../orgHeadlines";

describe("the pick cards' read", () => {
  // Two reads of the same URL at once made a cold All projects page take
  // 19 s: the cards now select from the overview's own read.
  it("shares the All projects read rather than making its own", () => {
    useOrgHeadlines(true);
    expect(h.overview).toHaveBeenCalledWith(
      headlineWindow(),
      true,
      headlinesFrom,
    );
  });
});

// Rows of the All projects read (E21), as much of each as the cards use.
const row = (id, value, label = "Resolution rate") => ({
  project_id: id,
  name: id,
  measure: value === undefined ? null : { id: "resolution_rate", label, value },
});

describe("each project's headline measure on its pick card", () => {
  it("reads the rate Topics measured as a whole percent", () => {
    const byProject = headlinesFrom({
      projects: [row("p1", 0.712), row("p2", 0.5)],
    });
    // Its window named. With Topics not live there is no week's count.
    expect(byProject.get("p1")).toEqual({
      label: "Resolution rate · 7 days",
      text: "71%",
      total: null,
    });
    expect(byProject.get("p2").text).toBe("50%");
  });

  // The card counts what the project's Topics tab and All projects count,
  // in its own unit, rather than its 30-day traces.
  it("counts the week Topics read, in the project's own unit", () => {
    const byProject = headlinesFrom({
      projects: [
        {
          ...row("p1", 0.71),
          topics_live: true,
          sessions: 184230,
          unit_label: { one: "session", many: "sessions" },
        },
        {
          ...row("p2", 0.6, "Task completed"),
          topics_live: true,
          sessions: 6190,
          unit_label: { one: "run", many: "runs" },
        },
        { ...row("p3", 0.5), topics_live: false, sessions: 12 },
      ],
    });
    expect(byProject.get("p1").total).toEqual({
      count: 184230,
      label: "Sessions · 7 days",
    });
    expect(byProject.get("p2")).toEqual({
      label: "Task completed · 7 days",
      text: "60%",
      total: { count: 6190, label: "Runs · 7 days" },
    });
    expect(byProject.get("p3").total).toBeNull();
  });

  it("says the share read where Topics reads a share by its setting", () => {
    const live = { topics_live: true, sessions: 807 };
    const byProject = headlinesFrom({
      projects: [
        { ...row("p1", 0.49), ...live, coverage_rate: 0.7 },
        { ...row("p2", 0.49), ...live, coverage_rate: 1 },
      ],
    });
    expect(byProject.get("p1").total.read).toBe("70% of sessions read");
    expect(byProject.get("p2").total.read).toBeUndefined();
  });

  it("leaves out a project Topics measured nothing for", () => {
    const byProject = headlinesFrom({
      projects: [row("p1", null), row("p2", undefined), row("p3", 0)],
    });
    expect(byProject.has("p1")).toBe(false);
    expect(byProject.has("p2")).toBe(false);
    // Nothing resolved is a measured 0%, not a missing measure.
    expect(byProject.get("p3").text).toBe("0%");
  });

  // To the hour, so the server's five-minute answer serves the next reads.
  it("reads the past week to the hour", () => {
    const now = Date.parse("2026-12-16T22:41:07Z");
    expect(headlineWindow(now)).toEqual({
      start: "2026-12-09T23:00:00.000Z",
      end: "2026-12-16T23:00:00.000Z",
    });
    expect(headlineWindow(now + 60_000)).toEqual(headlineWindow(now));
  });

  it("reads nothing from an empty or missing result", () => {
    expect(headlinesFrom(undefined).size).toBe(0);
    expect(headlinesFrom({ projects: [] }).size).toBe(0);
    expect(headlineText(Number.NaN)).toBeNull();
  });
});
