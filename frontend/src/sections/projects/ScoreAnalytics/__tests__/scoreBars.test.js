import { describe, expect, it } from "vitest";
import {
  barHeights,
  calmLine,
  isTooLong,
  scoreBars,
  spreadNames,
  toApiWindow,
  trendModel,
  trendSlots,
} from "../scoreBars";
import {
  WINDOW,
  items,
  label,
  overviewRow,
  starReport,
  thumbsReport,
} from "./fixtures";

const withScale = (report) => ({ ...report, scale: report.details.scale });
const numeric = (distribution, details) =>
  withScale(
    thumbsReport({
      distribution: {
        label: label("a"),
        kind: "numeric",
        categories: [],
        ...distribution,
      },
      details: {
        headline: { value: 5, category: null },
        scale: { min: 0, max: 10 },
        ...details,
      },
    }),
  );

describe("the bars of a score", () => {
  it("labels numeric histogram buckets by their range", () => {
    const bars = scoreBars(
      numeric({
        n: 6,
        buckets: [
          { lower: 0, upper: 2.5, count: 1 },
          { lower: 2.5, upper: 5, count: 5 },
        ],
        bucket_items: [items(1), items(4)],
      }),
    );
    expect(bars.map((bar) => [bar.name, bar.count])).toEqual([
      ["0–2.5", 1],
      ["2.5–5", 5],
    ]);
    expect(bars[1].items).toEqual(items(4));
    // The last range includes its end, the others stop before it.
    expect(bars.map((bar) => bar.bar.isLast)).toEqual([false, true]);
  });

  it("labels a single-value bucket by the value", () => {
    const [bar] = scoreBars(
      numeric({
        n: 3,
        buckets: [{ lower: 3, upper: 3, count: 3 }],
        bucket_items: [items(3)],
      }),
    );
    expect(bar.name).toBe("3");
  });

  it("counts categorical values and marks the one the headline names", () => {
    const bars = scoreBars(withScale(thumbsReport()));
    expect(
      bars.map((bar) => [bar.name, bar.count, bar.share, bar.isHeadline]),
    ).toEqual([
      ["Thumbs up", 3, 0.75, true],
      ["Thumbs down", 1, 0.25, false],
    ]);
  });

  it("lists stars from the best down, each with its own traces", () => {
    const bars = scoreBars(withScale(starReport([2, 0, 1, 0, 4])));
    expect(bars.map((bar) => bar.name)).toEqual([
      "5 stars",
      "4 stars",
      "3 stars",
      "2 stars",
      "1 star",
    ]);
    expect(bars[4]).toMatchObject({
      count: 2,
      items: items(2),
      bar: { lower: 1 },
    });
  });

  it("never draws something as nothing", () => {
    expect(barHeights([1000, 1, 0])).toEqual([100, 6, 0]);
    expect(barHeights([0, 0])).toEqual([0, 0]);
    expect(barHeights([])).toEqual([]);
  });
});

describe("the trend", () => {
  const point = (date, rest) => ({
    date,
    n: 1,
    mean: null,
    ratios: [],
    ...rest,
  });

  it("draws every day of the range, so a gap looks like one", () => {
    const local = (day) => new Date(2026, 10, day).toISOString();
    const slots = trendSlots([point("2026-11-02"), point("2026-11-05")], {
      step: "day",
      window: { start: local(1), end: local(7) },
      now: Date.parse("2026-12-01T00:00:00Z"),
    });
    expect(slots.map((slot) => [slot.date, Boolean(slot.empty)])).toEqual([
      ["2026-11-01", true],
      ["2026-11-02", false],
      ["2026-11-03", true],
      ["2026-11-04", true],
      ["2026-11-05", false],
      ["2026-11-06", true],
    ]);
    // A day without answers has its hours and nothing to open.
    expect(slots[0]).toMatchObject({ n: 0, start: local(1), end: local(2) });
    expect(slots[0].items).toBeUndefined();
  });

  it("stops today, and goes by the week where the server does", () => {
    const now = new Date(2026, 10, 3, 12).getTime();
    const window = {
      start: new Date(2026, 10, 1).toISOString(),
      end: new Date(2026, 11, 1).toISOString(),
    };
    expect(
      trendSlots([], { step: "day", window, now }).map((slot) => slot.date),
    ).toEqual(["2026-11-01", "2026-11-02", "2026-11-03"]);
    // 1 November 2026 is a Sunday: its week began on 26 October.
    expect(
      trendSlots([], {
        step: "week",
        window,
        now: new Date(2026, 10, 12).getTime(),
      }).map((slot) => slot.date),
    ).toEqual(["2026-10-26", "2026-11-02", "2026-11-09"]);
  });

  it("says how many days of a week that the range cuts are in it", () => {
    const at = (month, day, hour = 0) =>
      new Date(2026, month, day, hour).toISOString();
    const days = (start, end, now = Date.parse(at(11, 31))) =>
      trendSlots([], { step: "week", window: { start, end }, now }).map(
        (slot) => slot.days ?? 7,
      );
    // From Thursday 26 November to the Saturday that is running.
    expect(days(at(10, 26), at(11, 27), Date.parse(at(11, 26, 9)))).toEqual([
      4, 7, 7, 7, 6,
    ]);
    // From a Monday to a Sunday's end: whole weeks.
    expect(days(at(10, 2), at(10, 16))).toEqual([7, 7]);
    // Days are never cut: each is drawn for itself.
    const [first] = trendSlots([], {
      step: "day",
      window: { start: at(10, 26, 5), end: at(10, 28) },
      now: Date.parse(at(11, 31)),
    });
    expect(first).not.toHaveProperty("days");
  });

  it("plots the daily mean on the scale of the score", () => {
    const model = trendModel({
      ...numeric({}, { before: { n: 9, value: 2.5 } }),
      trend: [point("2026-11-01", { mean: 5 }), { date: "x", empty: true }],
    });
    expect([model.min, model.max]).toEqual([0, 10]);
    expect(model.points.map((slot) => slot.height)).toEqual([0.5, null]);
    expect(model.before).toEqual({ value: 2.5, height: 0.25 });
  });

  it("widens the scale to answers outside it", () => {
    const model = trendModel({
      ...numeric({}, { before: null }),
      trend: [point("2026-11-01", { mean: 12 })],
    });
    expect(model.max).toBe(12);
    expect(model.before).toBeNull();
  });

  it("plots the share of the value the headline names", () => {
    const model = trendModel(withScale(thumbsReport()));
    expect(model.points.map((slot) => slot.value)).toEqual([1, 0]);
    expect([model.min, model.max]).toEqual([0, 1]);
  });

  it("plots how many were written for a text score", () => {
    const model = trendModel(
      withScale(
        thumbsReport({ distribution: { label: label("w"), kind: "text" } }),
      ),
    );
    expect(model.points.map((slot) => slot.value)).toEqual([3, 1]);
    expect(model.before).toBeNull();
  });
});

describe("the asked range", () => {
  it("sends the picked local window as ISO instants", () => {
    const start = new Date(2026, 10, 1, 0, 0, 0);
    const end = new Date(2026, 10, 8, 0, 0, 0);
    expect(toApiWindow(["2026-11-01 00:00:00", "2026-11-08 00:00:00"])).toEqual(
      {
        start_date: start.toISOString(),
        end_date: end.toISOString(),
      },
    );
    expect(toApiWindow(null)).toBeNull();
    expect(toApiWindow(["yesterday", "2026-11-08 00:00:00"])).toBeNull();
    // One that ends before it starts holds nothing to ask for.
    expect(
      toApiWindow(["2026-11-08 00:00:00", "2026-11-01 00:00:00"]),
    ).toBeNull();
    expect(WINDOW.start).toBe("2026-11-01T00:00:00Z");
  });

  it("starts a range of days back with its first day", () => {
    const picked = ["2026-11-01 14:00:00", "2026-12-02 00:00:00"];
    const from = (option) => toApiWindow(picked, option).start_date;
    expect(from("30D")).toBe(new Date(2026, 10, 1).toISOString());
    // Ten past midnight the picker's start is an hour of the day before.
    expect(
      toApiWindow(["2026-10-31 23:30:00", "2026-12-02 00:00:00"], "30D")
        .start_date,
    ).toBe(from("30D"));
    expect(
      toApiWindow(["2026-09-01 09:00:00", "2026-12-02 00:00:00"], "3M")
        .start_date,
    ).toBe(new Date(2026, 8, 1).toISOString());
    // Picked by hand, the hour is meant.
    expect(from("Custom")).toBe(new Date(2026, 10, 1, 14).toISOString());
  });

  it("knows a range the server would refuse", () => {
    const years = (n) =>
      toApiWindow([`${2026 - n}-11-01 00:00:00`, "2026-11-01 00:00:00"]);
    expect(isTooLong(years(1))).toBe(false);
    expect(isTooLong(years(2))).toBe(true);
  });
});

describe("the line through the days", () => {
  const day = (n, value) => ({ n, value });
  const month = (n) =>
    Array.from({ length: 30 }, (_, index) => day(n, index % 2 ? 1 : 0));

  it("holds the days up to each where a day holds few answers", () => {
    const { values, over } = calmLine(month(4), "day");
    expect(over).toBe(7);
    // It starts with the seventh day, the first that has seven behind it.
    expect(values.slice(0, 6)).toEqual(Array(6).fill(null));
    // Up and down each day, and the line stays where they are on average.
    const drawn = values.slice(6);
    expect(Math.max(...drawn)).toBeLessThan(0.6);
    expect(Math.min(...drawn)).toBeGreaterThan(0.4);
  });

  it("ends with what the last seven days say together", () => {
    // Four good days at the end of a poor month are four of the last seven.
    const points = [
      ...Array.from({ length: 26 }, () => day(2, 0)),
      ...Array.from({ length: 4 }, () => day(4, 1)),
    ];
    const { values } = calmLine(points, "day");
    expect(values[29]).toBeCloseTo(16 / 22);
    const report = withScale(thumbsReport());
    const { line } = trendModel({
      ...report,
      trend: points.map(({ n, value }, index) => ({
        date: String(index),
        n,
        ratios: [{ value: "up", ratio: value }],
      })),
    });
    expect(line.end.value).toBeCloseTo(16 / 22);
    expect(line.end.height).toBe(line.heights[29]);
    // A line through the days themselves needs no name at its end.
    expect(trendModel(report).line.end).toBeNull();
  });

  it("weighs a day by its answers, and draws nothing where none are", () => {
    const points = [
      ...Array.from({ length: 5 }, () => day(0, null)),
      day(9, 1),
      day(1, 0),
      ...Array.from({ length: 13 }, () => day(0, null)),
    ];
    const { values } = calmLine(points, "day");
    expect(values[5]).toBeNull();
    expect(values[6]).toBe(0.9);
    expect(values[12]).toBe(0);
    expect(values[13]).toBeNull();
  });

  it("is the days themselves where they are steady, few, or weeks", () => {
    const same = (points, step) => calmLine(points, step).over === 1;
    expect(same(month(40), "day")).toBe(true);
    expect(same(month(4).slice(0, 7), "day")).toBe(true);
    expect(same(month(4), "week")).toBe(true);
    expect(same(month(4), "day")).toBe(false);
  });
});

describe("the small drawing of a row", () => {
  it("names every bar with its share", () => {
    expect(
      spreadNames(
        overviewRow("c", {
          n: 40,
          spread: [
            { value: "Correct", lower: null, upper: null, count: 30 },
            { value: "Wrong", lower: null, upper: null, count: 0 },
            { value: null, lower: null, upper: null, count: 10 },
          ],
        }),
      ),
    ).toEqual([
      { name: "Correct", share: "75%" },
      { name: "Wrong", share: "0%" },
      { name: "All others", share: "25%" },
    ]);
    const bar = (lower, upper, count) => ({ value: null, lower, upper, count });
    expect(
      spreadNames(overviewRow("s", { n: 2, spread: [bar(1, 1, 2)] })),
    ).toEqual([{ name: "1 star", share: "100%" }]);
    expect(
      spreadNames(
        overviewRow("a", {
          n: 2,
          scale: { min: 0, max: 10 },
          spread: [bar(0, 5, 1)],
        }),
      )[0].name,
    ).toBe("0–5");
  });
});
