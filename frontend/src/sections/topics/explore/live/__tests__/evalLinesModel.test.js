import { describe, expect, it } from "vitest";
import {
  chartMarks,
  dayPosition,
  marksOnDay,
  marksWords,
  missedRuns,
  releaseStep,
  seriesWindow,
} from "../evalLinesModel";

// Evals vs users: the releases and the eval's version change on its days,
// and the "Missed" wedge, which after a release users stepped down on
// counts only the gap that opened since.

const DAYS = Array.from(
  { length: 14 },
  (_, i) => `2026-12-${String(i + 1).padStart(2, "0")}`,
);
// Users at `before` for Dec 1–7 and `after` from Dec 8; the eval steady.
const stepped = (before, after, evalRate) =>
  DAYS.map((date, i) => ({
    date,
    outcome: i < 7 ? before : after,
    eval: evalRate,
  }));
const FLAT = stepped(0.8, 0.8, 0.8);
// Prompt v2.4 lands late on Dec 7; Dec 8 is the first day after it.
const RELEASE = {
  id: "r1",
  name: "Prompt v2.4",
  t: Date.parse("2026-12-07T23:59:00Z"),
};
const EVAL_CHANGE = { label: "Tone v4", at: "2026-12-03T10:00:00Z" };

describe("dayPosition", () => {
  it("places a time by its day, the first day's start at 0", () => {
    expect(dayPosition(FLAT, Date.parse("2026-12-01T00:00:00Z"))).toBe(0);
    expect(dayPosition(FLAT, Date.parse("2026-12-03T12:00:00Z"))).toBe(2.5);
    // A time on the last day still lands on the chart.
    const late = Date.parse("2026-12-14T06:00:00Z");
    expect(dayPosition(FLAT, late)).toBeCloseTo(13.25);
  });

  it("leaves out a time outside the days, or days it cannot read", () => {
    expect(dayPosition(FLAT, Date.parse("2026-11-30T23:00:00Z"))).toBeNull();
    expect(dayPosition(FLAT, Date.parse("2026-12-15T00:00:00Z"))).toBeNull();
    expect(dayPosition([{ date: "soon" }, { date: "later" }], 0)).toBeNull();
    expect(dayPosition(FLAT.slice(0, 1), 0)).toBeNull();
  });
});

describe("chartMarks", () => {
  it("keeps the releases and the eval's change on the days, oldest first", () => {
    const old = { id: "old", name: "Agent 1.8", t: Date.parse("2026-11-20") };
    const marks = chartMarks(FLAT, [RELEASE, old], EVAL_CHANGE);
    expect(marks.map((mark) => [mark.kind, mark.name])).toEqual([
      ["eval", "Tone v4"],
      ["release", "Prompt v2.4"],
    ]);
    // Each on its own day's point: Dec 7 and Dec 3.
    expect(marks.map((mark) => mark.at)).toEqual([2, 6]);
  });

  it("has no eval mark without a named change inside the days", () => {
    const before = { label: "Tone v4", at: "2026-11-01T00:00:00Z" };
    expect(chartMarks(FLAT, [], null)).toEqual([]);
    expect(chartMarks(FLAT, [], { ...EVAL_CHANGE, label: "" })).toEqual([]);
    expect(chartMarks(FLAT, [], before)).toEqual([]);
  });
});

describe("releaseStep", () => {
  it("finds the release users stepped down 5+ points on", () => {
    const series = stepped(0.9, 0.6, 0.9);
    const marks = chartMarks(series, [RELEASE], null);
    expect(releaseStep(series, marks)).toEqual({ index: 7, mark: marks[0] });
  });

  it("finds none where users held steady across it", () => {
    const series = stepped(0.8, 0.78, 0.9);
    const marks = chartMarks(series, [RELEASE], null);
    expect(releaseStep(series, marks)).toBeNull();
  });
});

describe("missedRuns", () => {
  it("covers the days the eval sits 10+ points over users", () => {
    const series = stepped(0.9, 0.6, 0.9);
    expect(missedRuns(series)).toEqual([[7, 8, 9, 10, 11, 12, 13]]);
  });

  it("after a release step, counts only the gap that opened since", () => {
    // The eval sat 12 points over users from the start; after the release
    // users fall 6 more points, so the gap grows by 6, not 10.
    const series = stepped(0.8, 0.74, 0.92);
    const step = releaseStep(series, chartMarks(series, [RELEASE], null));
    expect(step?.index).toBe(7);
    expect(missedRuns(series)).toEqual([DAYS.map((_, i) => i)]);
    expect(missedRuns(series, step)).toEqual([]);
  });

  it("after a release step, starts the wedge at the release", () => {
    // The 12-point gap before is the eval's own; from Dec 8 it grew 20.
    const series = stepped(0.8, 0.6, 0.92);
    const step = releaseStep(series, chartMarks(series, [RELEASE], null));
    expect(missedRuns(series, step)).toEqual([[7, 8, 9, 10, 11, 12, 13]]);
  });

  it("needs two days in a row to draw", () => {
    const series = FLAT.map((day, i) => (i === 3 ? { ...day, eval: 1 } : day));
    expect(missedRuns(series)).toEqual([]);
  });
});

describe("words", () => {
  const marks = chartMarks(FLAT, [RELEASE], EVAL_CHANGE);

  it("names the marks for the chart's accessible name", () => {
    expect(marksWords(marks)).toBe(
      ". Releases: Prompt v2.4 on Dec 7. Eval changed: Tone v4 on Dec 3",
    );
    expect(marksWords([])).toBe("");
  });

  it("names a day's marks for its hover", () => {
    expect(marksOnDay(marks, 6)).toEqual(["Prompt v2.4"]);
    expect(marksOnDay(marks, 2)).toEqual(["Tone v4 (eval changed)"]);
    expect(marksOnDay(marks, 9)).toEqual([]);
  });

  it("reads the releases over the series' days", () => {
    expect(seriesWindow(FLAT)).toEqual({
      start: "2026-12-01T00:00:00.000Z",
      end: "2026-12-15T00:00:00.000Z",
    });
    expect(seriesWindow([])).toBeNull();
  });
});
