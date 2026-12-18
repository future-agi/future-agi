import { describe, expect, it } from "vitest";
import {
  CATEGORY_PALETTE,
  OTHER_COLOR,
  OTHER_ID,
  buildAreaSeries,
  colorFor,
  railSegments,
  reportColorOrder,
} from "../insightsDistribution";
import { nearestIndex, tickLabels, trendGeometry } from "../insightsTrend";

const run = (id, createdAt, distribution) => ({
  id,
  status: "completed",
  created_at: createdAt,
  finished_at: createdAt,
  distribution,
});

const runs = [
  run("r2", "2026-10-15T09:00:00Z", [
    { category_id: "a", name: "Alpha", count: 6 },
    { category_id: "b", name: "Beta", count: 2 },
    { category_id: "o", name: "Other", count: 2, status: "unmatched" },
  ]),
  run("r1", "2026-10-14T09:00:00Z", [
    { category_id: "a", name: "Alpha", count: 3 },
    { category_id: "b", name: "Beta (old name)", count: 1 },
  ]),
  { id: "r3", status: "failed", created_at: "2026-10-16T09:00:00Z" },
];

describe("buildAreaSeries", () => {
  const { series, rows } = buildAreaSeries(runs, { order: ["a", "b"] });

  it("marks a run that found its categories afresh", () => {
    const fresh = buildAreaSeries(
      [
        { ...runs[0], taxonomy_mode: "discover" },
        { ...runs[1], taxonomy_mode: "discover" },
      ],
      { order: ["a", "b"] },
    );
    expect(fresh.rows.map((r) => r.fresh)).toEqual([true, true]);
    expect(rows.map((r) => r.fresh)).toEqual([false, false]);
  });

  it("orders completed runs oldest first with shares that sum to 1", () => {
    expect(rows.map((r) => r.runId)).toEqual(["r1", "r2"]);
    expect(rows[0].shares).toEqual({ a: 0.75, b: 0.25 });
    expect(rows[1].shares).toEqual({ a: 0.6, b: 0.2, [OTHER_ID]: 0.2 });
    expect(rows[1].counts).toEqual({ a: 6, b: 2, [OTHER_ID]: 2 });
  });

  it("keeps each category's slot colour and puts a grey Other last", () => {
    expect(series).toEqual([
      { id: "a", name: "Alpha", color: CATEGORY_PALETTE.light[0] },
      { id: "b", name: "Beta", color: CATEGORY_PALETTE.light[1] },
      { id: OTHER_ID, name: "Other", color: OTHER_COLOR.light, muted: true },
    ]);
  });

  it("preserves eight named identities, each with a hue, before folding the tail", () => {
    const many = Array.from({ length: 10 }, (_, i) => ({
      category_id: `c${i}`,
      name: `C${i}`,
      count: 1,
    }));
    const order = many.map((d) => d.category_id);
    const result = buildAreaSeries([run("x", "2026-10-15T00:00:00Z", many)], {
      order,
    });
    expect(result.series).toHaveLength(9);
    expect(result.series.map((entry) => entry.id)).toEqual([
      "c0",
      "c1",
      "c2",
      "c3",
      "c4",
      "c5",
      "c6",
      "c7",
      OTHER_ID,
    ]);
    // Slots five to eight take the lighter step of the four hues.
    expect(result.series.slice(4, 8).map((entry) => entry.color)).toEqual(
      CATEGORY_PALETTE.light.slice(4, 8),
    );
    expect(result.rows[0].counts.c3).toBe(1);
    expect(result.rows[0].counts[OTHER_ID]).toBe(2);
    expect(
      Object.values(result.rows[0].counts).reduce(
        (sum, count) => sum + count,
        0,
      ),
    ).toBe(10);
    expect(many.map((entry) => entry.category_id)).toEqual(order);
  });
});

describe("the categories the trend names", () => {
  // A run's categories as `[id, count]`; each is named by its id in capitals.
  const tops = (...items) =>
    items.map(([category_id, count]) => ({
      category_id,
      name: category_id.toUpperCase(),
      count,
      status: "active",
    }));
  // As the report page draws it: the report's colour order, then the trend.
  const trendOf = (config) => {
    const order = reportColorOrder(config);
    return {
      order,
      ...buildAreaSeries(config.runs, { order, taxonomy: config.taxonomy }),
    };
  };
  const named = (series) =>
    series.filter((entry) => entry.id !== OTHER_ID).map((entry) => entry.id);

  it("gives every category with a hue its card name and colour, while a newer run is unfinished", () => {
    const latest = run(
      "r3",
      "2026-10-03T09:00:00Z",
      tops(["y", 50], ["x", 5], ["w", 5]),
    );
    // Started after it, with counts of its own.
    const newer = {
      ...run("r4", "2026-10-04T09:00:00Z", tops(["p", 90], ["x", 80])),
      status: "running",
    };
    const config = {
      taxonomy: {},
      latest_run: newer,
      runs: [
        newer,
        latest,
        run("r2", "2026-10-02T09:00:00Z", tops(["u", 9], ["v", 8])),
        run("r1", "2026-10-01T09:00:00Z", tops(["x", 30], ["t", 20])),
      ],
    };
    const { order, series } = trendOf(config);
    // The card as it was before the newer run started.
    const card = railSegments({ taxonomy: {}, latest_run: latest });
    expect(card.map((segment) => segment.id)).toEqual(["y", "w", "x"]);
    card.forEach((segment) =>
      expect(series.find((entry) => entry.id === segment.id)).toEqual({
        id: segment.id,
        name: segment.name,
        color: segment.color,
      }),
    );
    // Six categories in the order, all within the eight hues.
    const hued = order.filter((id) => colorFor(id, order));
    expect(hued).toEqual(order);
    expect(hued).toHaveLength(6);
    hued.forEach((id) =>
      expect(series.find((entry) => entry.id === id)?.color).toBe(
        colorFor(id, order),
      ),
    );
  });

  it("names eight in the report's order, the oldest run's before the next oldest's", () => {
    const latest = run(
      "r3",
      "2026-10-03T09:00:00Z",
      tops(
        ["l1", 60],
        ["l2", 50],
        ["l3", 40],
        ["l4", 30],
        ["l5", 20],
        ["l6", 10],
      ),
    );
    const config = {
      taxonomy: {},
      latest_run: latest,
      runs: [
        latest,
        run(
          "r2",
          "2026-10-02T09:00:00Z",
          tops(["m1", 30], ["m2", 20], ["m3", 10]),
        ),
        run(
          "r1",
          "2026-10-01T09:00:00Z",
          tops(["o1", 30], ["o2", 20], ["o3", 10]),
        ),
      ],
    };
    const { series, rows } = trendOf(config);
    // The latest run's six, then the oldest run's two largest: the first
    // eight slots, each with a hue.
    expect(named(series)).toEqual([
      "l1",
      "l2",
      "l3",
      "l4",
      "l5",
      "l6",
      "o1",
      "o2",
    ]);
    expect(series.at(-1).id).toBe(OTHER_ID);
    // What is left to Other: the oldest run's smallest, all of the middle
    // run's, none of the latest's.
    const other = rows.map((row) => row.counts[OTHER_ID]);
    expect(other).toEqual([10, 60, undefined]);
  });

  it("fills the names a saved category leaves unused from the oldest run first", () => {
    // Six saved categories that no run has (each found its own), so only
    // two of the first eight slots are drawn.
    const saved = ["s1", "s2", "s3", "s4", "s5", "s6"];
    const latest = run(
      "r2",
      "2026-10-02T09:00:00Z",
      tops(["l1", 40], ["l2", 30], ["l3", 20], ["l4", 10]),
    );
    const oldest = run(
      "r1",
      "2026-10-01T09:00:00Z",
      tops(
        ["o1", 60],
        ["o2", 50],
        ["o3", 40],
        ["o4", 30],
        ["o5", 20],
        ["o6", 10],
      ),
    );
    const { series, rows } = trendOf({
      taxonomy: { tops: saved.map((id) => ({ id, name: id.toUpperCase() })) },
      latest_run: latest,
      runs: [latest, oldest],
    });
    // The two drawn slots, then the rest of the oldest run, then the next.
    expect(named(series)).toEqual([
      "o1",
      "o2",
      "o3",
      "o4",
      "o5",
      "o6",
      "l1",
      "l2",
    ]);
    expect(rows.map((row) => row.counts[OTHER_ID])).toEqual([undefined, 30]);
  });

  it("keeps the latest completed run named and coloured after several unrelated runs", () => {
    const latest = run(
      "r5",
      "2026-10-05T09:00:00Z",
      tops(["new1", 7], ["new2", 3]),
    );
    const unrelated = [4, 3, 2, 1].map((n) =>
      run(
        `r${n}`,
        `2026-10-0${n}T09:00:00Z`,
        tops([`a${n}`, 9], [`b${n}`, 8], [`c${n}`, 7]),
      ),
    );
    // A newer run failed, with counts of its own.
    const failed = {
      ...run("r6", "2026-10-06T09:00:00Z", tops(["d6", 40], ["e6", 30])),
      status: "failed",
    };
    const { series, rows } = trendOf({
      taxonomy: {},
      latest_run: failed,
      runs: [failed, latest, ...unrelated],
    });
    expect(series.slice(0, 2)).toEqual([
      { id: "new1", name: "NEW1", color: CATEGORY_PALETTE.light[0] },
      { id: "new2", name: "NEW2", color: CATEGORY_PALETTE.light[1] },
    ]);
    expect(rows.at(-1).runId).toBe("r5");
    expect(rows.at(-1).counts).toEqual({ new1: 7, new2: 3 });
    expect(named(series)).toHaveLength(8);
  });

  it("names as many of two runs' ten topics as the identity limit allows, the older run's among them", () => {
    const latest = run(
      "r2",
      "2026-10-02T09:00:00Z",
      tops(["l1", 50], ["l2", 40], ["l3", 30], ["l4", 20], ["l5", 10]),
    );
    const oldest = run(
      "r1",
      "2026-10-01T09:00:00Z",
      tops(["o1", 50], ["o2", 40], ["o3", 30], ["o4", 20], ["o5", 10]),
    );
    const { series, rows } = trendOf({
      taxonomy: {},
      latest_run: latest,
      runs: [latest, oldest],
    });
    // Eight names, the most there are, each in one of the eight hues: the
    // latest run's five, then the older run's three largest. Its two
    // smallest are left to Other.
    expect(named(series)).toEqual([
      "l1",
      "l2",
      "l3",
      "l4",
      "l5",
      "o1",
      "o2",
      "o3",
    ]);
    expect(rows.map((row) => row.counts[OTHER_ID])).toEqual([30, undefined]);
    expect(rows[0].counts).not.toHaveProperty("o4");
    expect(rows[0].counts).not.toHaveProperty("o5");
    expect(rows[1].counts).toHaveProperty("l5");
  });

  it("names the report's saved categories before older runs' own", () => {
    const saved = ["t1", "t2", "t3", "t4", "t5", "t6"];
    const latest = run(
      "r2",
      "2026-10-02T09:00:00Z",
      tops(...saved.map((id, i) => [id, 60 - i * 10])),
    );
    // An earlier run that found its own categories.
    const discovered = run(
      "r1",
      "2026-10-01T09:00:00Z",
      tops(["a1", 9], ["a2", 8], ["a3", 7], ["a4", 6]),
    );
    const { series } = trendOf({
      taxonomy: { tops: saved.map((id) => ({ id, name: id.toUpperCase() })) },
      latest_run: latest,
      runs: [latest, discovered],
    });
    expect(named(series)).toEqual([...saved, "a1", "a2"]);
  });
});

describe("trendGeometry", () => {
  const { rows, series } = buildAreaSeries(runs, { order: ["a", "b"] });
  const geometry = trendGeometry({
    rows,
    series,
    width: 440,
    height: 128,
    margin: { top: 8, right: 0, bottom: 20, left: 40 },
  });

  it("spans the plot area by run time", () => {
    expect(geometry.inner).toEqual({
      left: 40,
      right: 440,
      top: 8,
      bottom: 108,
    });
    expect(geometry.xs).toEqual([40, 440]);
    expect(geometry.yOf(0)).toBe(108);
    expect(geometry.yOf(1)).toBe(8);
  });

  it("stacks one closed band per series from the bottom up", () => {
    expect(geometry.bands.map((b) => b.id)).toEqual(["a", "b", OTHER_ID]);
    // Alpha: 75% then 60% of the height, from the baseline.
    expect(geometry.bands[0].d).toBe("M40,33L440,48L440,108L40,108Z");
    // Other only exists in the second run: zero-height at the first.
    expect(geometry.bands[2].d).toBe("M40,8L440,8L440,28L40,8Z");
  });

  it("spreads runs evenly when their times are equal", () => {
    const same = trendGeometry({
      rows: [
        { time: 5, shares: {} },
        { time: 5, shares: {} },
        { time: 5, shares: {} },
      ],
      series: [],
      width: 240,
      height: 100,
      margin: { top: 0, right: 0, bottom: 0, left: 40 },
    });
    expect(same.xs).toEqual([40, 140, 240]);
  });
});

describe("a rediscovered run", () => {
  // Two runs on the saved categories, then one that found its own.
  const series = [
    { id: "a", color: "#a" },
    { id: "b", color: "#b" },
    { id: "c", color: "#c" },
  ];
  const rows = [
    { time: 0, fresh: true, shares: { a: 0.5, b: 0.5 } },
    { time: 50, shares: { a: 0.75, b: 0.25 } },
    { time: 100, fresh: true, shares: { c: 1 } },
  ];
  const geometry = trendGeometry({
    rows,
    series,
    width: 240,
    height: 100,
    margin: { top: 0, right: 0, bottom: 0, left: 40 },
  });

  it("is never joined to the runs before it", () => {
    expect(geometry.xs).toEqual([40, 140, 240]);
    // The earlier categories end at the last run that had them...
    expect(geometry.bands[0].d).toBe("M40,50L140,25L140,100L40,100Z");
    expect(geometry.bands[1].d).toBe("M40,0L140,0L140,25L40,50Z");
    // ...and the run alone after the break is a column of its own, kept
    // inside the plot.
    expect(geometry.bands[2].d).toBe("M224,0L240,0L240,100L224,100Z");
  });

  it("marks the break between them", () => {
    expect(geometry.breaks).toEqual([{ index: 2, x: 182 }]);
  });

  it("keeps a column clear of a run close beside it", () => {
    const close = trendGeometry({
      rows: [rows[0], rows[1], { ...rows[2], time: 52 }],
      series,
      width: 240,
      height: 100,
      margin: { top: 0, right: 0, bottom: 0, left: 40 },
    });
    const [left] = close.bands[2].d.slice(1).split(",").map(Number);
    expect(left).toBeGreaterThanOrEqual(close.xs[1]);
    expect(close.breaks[0].x).toBeGreaterThanOrEqual(close.xs[1]);
  });
});

describe("nearestIndex and tickLabels", () => {
  it("picks the closest run", () => {
    expect(nearestIndex([40, 140, 240], 100)).toBe(1);
    expect(nearestIndex([40, 140, 240], 0)).toBe(0);
    expect(nearestIndex([], 10)).toBe(-1);
  });

  const extent = ({ index, anchor }, xs, texts) => {
    const w = texts[index].length * 6.5;
    const x = xs[index];
    return anchor === "start"
      ? [x, x + w]
      : anchor === "end"
        ? [x - w, x]
        : [x - w / 2, x + w / 2];
  };

  it("labels every run that fits, anchored inside the chart", () => {
    const xs = [40, 340, 640];
    const texts = ["Oct 20", "Oct 24", "Oct 28"];
    expect(tickLabels({ xs, texts, left: 0, right: 652 })).toEqual([
      { index: 0, anchor: "middle" },
      { index: 1, anchor: "middle" },
      { index: 2, anchor: "end" },
    ]);
  });

  it("never overlaps runs close in time, keeping the run on screen", () => {
    // 1:50 AM, then two runs ten minutes apart at the right edge.
    const xs = [40, 630, 640];
    const texts = ["1:50 AM", "6:09 AM", "6:19 AM"];
    const shown = tickLabels({ xs, texts, current: 1, left: 0, right: 652 });
    expect(shown.map((t) => t.index)).toEqual([0, 1]);
    const many = Array.from({ length: 30 }, (_, i) => 40 + i * 20);
    const labels = many.map((_, i) => `${i + 1}:00 AM`);
    const spread = tickLabels({
      xs: many,
      texts: labels,
      current: 12,
      left: 0,
      right: 652,
    });
    expect(spread.map((t) => t.index)).toContain(12);
    expect(spread.map((t) => t.index)).toContain(29);
    const boxes = spread
      .map((t) => extent(t, many, labels))
      .sort((a, b) => a[0] - b[0]);
    boxes.slice(1).forEach((box, i) => {
      expect(box[0]).toBeGreaterThan(boxes[i][1]);
    });
    boxes.forEach(([from, to]) => {
      expect(from).toBeGreaterThanOrEqual(0);
      expect(to).toBeLessThanOrEqual(652);
    });
  });

  it("doesn't repeat a day two runs share", () => {
    const shown = tickLabels({
      xs: [40, 340, 640],
      texts: ["Oct 20", "Oct 28", "Oct 28"],
      left: 0,
      right: 652,
    });
    expect(shown.map((t) => t.index)).toEqual([0, 2]);
  });
});
