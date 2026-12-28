import { describe, it, expect } from "vitest";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import { boundedReader } from "../../boundedReader";
import { unitsFromRun } from "./fixtures/unitsFromRun";
import { baselineFromRun } from "../compare";
import { topicsOverview } from "../topicsFromInsights";
import {
  anchorText,
  compactUsd,
  daySpan,
  deltaText,
  exploreData,
  greyTip,
  highlights,
  metric,
  signedChange,
  splitGroups,
  stepText,
  waterfall,
  withinWindow,
  versionMarker,
} from "../exploreModel";
import { topicsCsv } from "../topicsCsv";

const run = runFixture.result;
const config = { id: run.config_id };
const overview = topicsOverview("want", config, run);
const units = unitsFromRun(run);
const data = (changes = {}) =>
  exploreData({ overview, config, run, units, ...changes });
// The saved fixture has fewer than 100 included sessions. Generate a
// complete larger population to exercise the floor exactly on either side.
const splitData = (n) => {
  const rows = Array.from({ length: 120 }, (_, i) => ({
    ...units[i % units.length],
    unit_id: String(i),
  }));
  return data({
    units: rows,
    overview: {
      ...overview,
      totals: { ...overview.totals, sessions: rows.length },
    },
    subset: rows.slice(0, n),
    splitId: "outcome",
  });
};
describe("Topics report exploration", () => {
  it("preserves the aggregate report when a session page is incomplete", () => {
    const partial = data({ units: units.slice(0, 10) });
    expect(partial.fields).toEqual([]);
    expect(partial.topics.map((t) => t.sessions)).toEqual(
      overview.topics.map((t) => t.sessions),
    );
    expect(partial.topics[0].daily).toEqual([]);
  });
  it("recomputes a subset without painting full-run comparisons on it", () => {
    const selection = units
      .filter((u) => u.category_id === overview.topics[0].id)
      .slice(0, 3);
    expect(selection).toHaveLength(3);
    const subset = data({ subset: selection, baseline: baselineFromRun(run) });
    expect(subset.subset.matched).toBe(3);
    expect(subset.topics).toHaveLength(1);
    expect(subset.topics[0].share).toBe(1);
    expect(subset.topics[0].measure.delta).toBeNull();
    expect(subset.compare).toBeNull();
    expect(data({ subset: [] }).topics).toHaveLength(0);
  });
  it("enforces the report split minimum after filtering, including an active split", () => {
    const small = splitData(99);
    expect(small.splitBlocked).toBe(true);
    expect(small.fields).toHaveLength(0);
    expect(small.splits).toHaveLength(0);
    expect(small.topics.every((t) => !t.cells.length)).toBe(true);
    const minimum = splitData(100);
    expect(minimum.splitBlocked).toBe(false);
    expect(minimum.splits.length).toBeGreaterThan(0);
  });
  it("compares like metrics and labels non-percent exports", () => {
    const current = data({
      baseline: baselineFromRun(run),
      measureId: "latency_p50",
    });
    expect(current.measure.unit).toBe("ms");
    expect(current.topics[0].measure.delta).toBe(0);
    expect(topicsCsv(current)).toContain("Latency p50 ms");
    expect(topicsCsv(current)).not.toContain("Resolution rate %");
  });
  it("keeps every session in a high-cardinality split with only six columns", () => {
    const groups = splitGroups(units, { value: (u) => u.unit_id });
    expect(groups).toHaveLength(6);
    expect(groups.at(-1).name).toBe("Other");
    expect(groups.flatMap((g) => g.rows)).toHaveLength(units.length);
    expect(data({ splitId: "outcome" }).splitBlocked).toBe(true);
    const split = splitData(120);
    expect(split.splits.length).toBeGreaterThan(1);
    split.topics.forEach((t) =>
      expect(t.cells.reduce((n, c) => n + (c?.n ?? 0), 0)).toBe(t.sessions),
    );
  });
  it("anchors the time range at the report end and intersects Observe matches", () => {
    const rows = ["2026-04-29", "2026-04-30", "2026-05-01", "2026-05-02"].map(
      (time, i) => ({ time, unit_id: String(i) }),
    );
    expect(withinWindow(rows, 2, "2026-05-01", ["0", "1", "3"])).toEqual([
      rows[1],
    ]);
    expect(withinWindow(rows, 0, null, [])).toEqual([]);
  });
  it("ranks by affected sessions, accounts for metric direction and never repeats cards", () => {
    const rows = [-0.3, 0.6, -0.1].map((delta, i) => ({
      sessions: [100, 120, 900][i],
      measure: { delta },
      chips: i === 1 ? ["new"] : [],
    }));
    expect(highlights(rows, { higher_is_better: true })).toEqual([
      rows[2],
      rows[1],
      rows[0],
    ]);
    expect(highlights(rows, { higher_is_better: false })[0]).toBe(rows[1]);
    expect(
      highlights(rows.slice(0, 1), { higher_is_better: true }),
    ).toHaveLength(1);
  });
  it("never leads with a handful of sessions while a topic has enough", () => {
    const few = { sessions: 5, measure: { delta: -0.8 }, chips: [] };
    const enough = { sessions: 30, measure: { delta: -0.01 }, chips: [] };
    const measure = { higher_is_better: true };
    expect(highlights([few, enough], measure)[0]).toBe(enough);
    // With none that has enough, the ranking is as before.
    const fewer = { sessions: 4, measure: { delta: -0.1 }, chips: [] };
    expect(highlights([fewer, few], measure)[0]).toBe(few);
  });
  it("bounds simultaneous detail reads and skips cancelled work", async () => {
    let active = 0,
      peak = 0;
    const received = [];
    const read = boundedReader(async (id) => {
      received.push(id);
      active += 1;
      peak = Math.max(peak, active);
      await Promise.resolve();
      active -= 1;
      return id;
    });
    const controller = new AbortController();
    const pending = Array.from({ length: 150 }, (_, i) =>
      read(i, i === 10 ? controller.signal : undefined),
    );
    controller.abort();
    await Promise.all(pending);
    expect(peak).toBe(4);
    expect(received).toHaveLength(149);
    expect(received).not.toContain(10);
  });
});

it("marks a new version only when its first sampled day differs", () => {
  const observation = (version, day) => ({
    time: `2026-10-${day}T00:00:00Z`,
    facets: { attributes: { prompt_version: version } },
  });
  const attrs = [{ key: "prompt_version" }];
  const old = observation("v1", "10"),
    next = observation("v2", "12");
  expect(versionMarker([next, old], attrs)).toEqual({
    date: "2026-10-12",
    label: "Prompt v2",
    key: "prompt_version",
  });
  expect(versionMarker([old, next, observation("v2", "10")], attrs)).toBeNull();
  expect(versionMarker([old], attrs)).toBeNull();
});

describe("change and amount formats", () => {
  it("prints a rate change in whole points wherever it shows", () => {
    expect(deltaText(-0.139, "pct")).toBe("↓ 14 pp");
    expect(deltaText(0.078, "pct")).toBe("↑ 8 pp");
    expect(deltaText(-0.31, "pct")).toBe("↓ 31 pp");
    expect(deltaText(-0.001, "pct")).toBe("↓ <1 pp");
  });

  it("writes a change nobody can vouch for with a sign, not an arrow", () => {
    expect(signedChange(deltaText(-0.02, "pct"))).toBe("−2 pp");
    expect(signedChange(deltaText(0.0062, "usd"))).toBe("+$0.0062");
  });

  it("says of a grey change why it is one", () => {
    const grey = { delta: 0.039, significant: false };
    // 54.2% to 58.1% on 2,201 sessions: real, and under the 5 points from
    // which a topic's change is called one.
    expect(greyTip({ ...grey, q: 0.007 }, "pct")).toBe("A small change");
    const noise = "Within the usual ups and downs";
    expect(greyTip({ ...grey, q: 0.4 }, "pct")).toBe(noise);
    expect(greyTip({ ...grey, delta: -0.11, q: 0.75 }, "pct")).toBe(noise);
    // Large and told from chance, on fewer than 30 sessions a side.
    const few = { ...grey, delta: 0.4, q: 0.02 };
    expect(greyTip(few, "pct")).toBe("Too few to judge");
    // Without the test's answer: small under the least, and from there either
    // noise or too few. 10% to 60% on 20 sessions is not the usual ups and downs.
    expect(greyTip(grey, "pct", 0.03)).toBe("Not clearly a change");
    expect(greyTip({ ...grey, delta: 0.02 }, "pct", 0.03)).toBe(
      "A small change",
    );
    expect(greyTip({ delta: 0.2, q: null }, "usd")).toBe(
      "Not tested, so it may be chance",
    );
    expect(greyTip({ delta: 0.2 }, "pct")).toBeUndefined();
  });

  it("names a day by its date, or by its hours when they are not its own", () => {
    const days = ["2026-12-21", "2026-12-22"];
    expect(daySpan(days, null, 1)).toBe("Dec 22");
    expect(daySpan(days, "2026-12-21T00:00:00+00:00", 1)).toBe("Dec 22");
    expect(daySpan(days, "2026-12-21T12:00:00+00:00", 1)).toBe(
      "Dec 22, 12:00 – Dec 23, 12:00 UTC",
    );
  });

  it("prints money and score changes to two significant figures", () => {
    expect(deltaText(0.0062, "usd")).toBe("↑ $0.0062");
    expect(deltaText(-0.06, "usd")).toBe("↓ $0.060");
    expect(deltaText(0.21, "score")).toBe("↑ 0.21");
    expect(deltaText(-120, "ms")).toBe("↓ 120 ms");
  });

  it("prints every score with the same precision", () => {
    expect(metric(3.6, "score")).toBe("3.6");
    expect(metric(3.81, "score")).toBe("3.8");
    expect(metric(4.04, "score")).toBe("4.0");
  });

  it("keeps every digit of a score of 100 or more", () => {
    // A numeric span attribute (a token count) shares the score unit.
    expect(metric(45.67, "score")).toBe("46");
    expect(metric(100, "score")).toBe("100");
    expect(metric(1234, "score")).toBe("1,234");
    expect(metric(1234.4, "score")).toBe("1,234");
    expect(deltaText(-1234, "score")).toBe("↓ 1,234");
    expect(stepText(1234, "score")).toBe("+1,234");
    expect(stepText(-0.21, "score")).toBe("−0.21");
    expect(anchorText(1234, "score")).toBe("1,234");
    expect(anchorText(3.81, "score")).toBe("3.8");
  });

  it("shortens an amount for a column or a total", () => {
    expect(compactUsd(1920.4)).toBe("$1.92k");
    expect(compactUsd(7840)).toBe("$7.84k");
    expect(compactUsd(884)).toBe("$884");
    expect(compactUsd(0.0062)).toBe("$0.0062");
    expect(compactUsd(null)).toBe("–");
  });

  it("prints What moved steps and anchors in the step unit", () => {
    expect(stepText(-2.1, "points")).toBe("−2.1");
    expect(stepText(0.2, "points")).toBe("+0.2");
    expect(stepText(-48, "count")).toBe("−48");
    expect(anchorText(0.751, "points")).toBe("75.1%");
    expect(anchorText(412, "count")).toBe("412");
  });
});

describe("What moved waterfall", () => {
  const items = [
    { kind: "start", topic_id: null, name: "Last week", value: 0.751 },
    {
      kind: "topic",
      topic_id: "cancel",
      name: "Cancel subscription",
      value: -2.5,
      parts: { rate: -2.5, volume: 0 },
      is_new: true,
    },
    {
      kind: "topic",
      topic_id: "refund",
      name: "Refund status",
      value: -2.1,
      parts: { rate: -2.0, volume: -0.1 },
      is_new: false,
    },
    {
      kind: "topic",
      topic_id: "mix",
      name: "Product questions",
      value: -0.6,
      parts: { rate: -0.1, volume: -0.5 },
      is_new: false,
    },
    {
      kind: "topic",
      topic_id: "track",
      name: "Track an order",
      value: 0.1,
      parts: { rate: 0.1, volume: 0 },
      is_new: false,
    },
    {
      kind: "others",
      topic_id: null,
      name: "Others (1)",
      value: 0.8,
      children: ["track"],
    },
    { kind: "end", topic_id: null, name: "This week", value: 0.707 },
  ];
  const extra = {
    mode: "compare",
    start: { label: "Last week", value: 0.751 },
    end: { label: "This week", value: 0.707 },
    step_unit: "points",
    higher_is_better: true,
  };

  it("walks from one number to the other, folded topics inside Others", () => {
    const model = waterfall(items, extra);
    expect(model.columns.map((c) => c.name)).toEqual([
      "Last week",
      "Cancel subscription",
      "Refund status",
      "Product questions",
      "Others (1)",
      "This week",
    ]);
    // A new topic and a change in who asked are volume; the rest by direction.
    expect(model.columns.map((c) => c.tone)).toEqual([
      "anchor",
      "volume",
      "worse",
      "volume",
      "better",
      "anchor",
    ]);
    const others = model.columns[4];
    expect(others.from).toBeCloseTo(69.9);
    expect(others.to).toBeCloseTo(70.7);
  });

  it("draws the No problem found step, so the steps reach the end", () => {
    // 60.0 + 3.6 (no problem) - 2.0 (topic) + 0.4 (Others) = 62.0
    const withNp = [
      { kind: "start", topic_id: null, name: "Last week", value: 0.6 },
      { kind: "topic", topic_id: "refund", name: "Refund", value: -2.0 },
      {
        kind: "topic",
        topic_id: null,
        np: true,
        name: "No problem found",
        value: 3.6,
      },
      {
        kind: "others",
        topic_id: null,
        name: "Others (0)",
        value: 0.4,
        children: [],
      },
      { kind: "end", topic_id: null, name: "This week", value: 0.62 },
    ];
    const { columns } = waterfall(withNp, {
      ...extra,
      start: { label: "Last week", value: 0.6 },
      end: { label: "This week", value: 0.62 },
    });
    expect(columns.map((c) => c.name)).toEqual([
      "Last week",
      "Refund",
      "No problem found",
      "Others (0)",
      "This week",
    ]);
    expect(columns[2]).toMatchObject({ kind: "step", key: "np" });
    expect(columns.at(-2).to).toBeCloseTo(columns.at(-1).to);
    // Opening Others never pulls the no-problem step into it.
    const opened = waterfall(withNp, extra, { expand: true });
    expect(opened.columns.filter((c) => c.key === "np")).toHaveLength(1);
  });

  it("calls no step of a cost better or worse, as nothing tests one", () => {
    const cost = { ...extra, step_unit: "usd", higher_is_better: false };
    const { columns } = waterfall(items, cost);
    expect(columns.map((c) => c.tone)).toEqual([
      "anchor",
      "volume",
      "neutral",
      "volume",
      "neutral",
      "anchor",
    ]);
  });

  it("stands the anchors on one floor and keeps every bar in the chart", () => {
    const { columns } = waterfall(items, extra);
    for (const column of columns) {
      expect(column.top).toBeGreaterThanOrEqual(0);
      expect(column.top + column.height).toBeLessThanOrEqual(1 + 1e-9);
    }
    expect(columns[0].top + columns[0].height).toBeCloseTo(1);
    expect(columns.at(-1).top + columns.at(-1).height).toBeCloseTo(1);
    // The end stands lower than the start, as 70.7% is below 75.1%.
    expect(columns.at(-1).top).toBeGreaterThan(columns[0].top);
  });

  it("marks a zoomed axis, whose floor is above 0, as broken", () => {
    expect(waterfall(items, extra).broken).toBe(true);
    const wide = waterfall(
      [
        { kind: "start", topic_id: null, name: "Last week", value: 0.1 },
        {
          kind: "topic",
          topic_id: "a",
          name: "A",
          value: 70,
          parts: { rate: 70, volume: 0 },
          is_new: false,
        },
        { kind: "end", topic_id: null, name: "This week", value: 0.8 },
      ],
      { ...extra, start: { label: "Last week", value: 0.1 } },
    );
    expect(wide.broken).toBe(false);
  });

  it("has no end in pull mode and no direction when the measure has none", () => {
    const pull = [
      { kind: "start", topic_id: null, name: "Project average", value: 0.72 },
      { kind: "topic", topic_id: "a", name: "A", value: 1.5 },
      { kind: "topic", topic_id: "b", name: "B", value: -1.5 },
    ];
    const model = waterfall(pull, {
      mode: "pull",
      step_unit: "points",
      start: { label: "Project average", value: 0.72 },
      end: { label: "Project average", value: 0.72 },
    });
    const kinds = model.columns.map((c) => c.kind);
    expect(kinds).toEqual(["start", "step", "step"]);
    expect(model.columns.map((c) => c.tone)).toEqual([
      "anchor",
      "neutral",
      "neutral",
    ]);
  });

  it("draws nothing without a starting number", () => {
    expect(waterfall([], {})).toBeNull();
  });

  it("opens Others into its topics' own steps, which still add up", () => {
    const model = waterfall(items, extra, { expand: true });
    // Track an order steps out and nothing is left folded, so Others goes.
    expect(model.columns.map((c) => c.name)).toEqual([
      "Last week",
      "Cancel subscription",
      "Refund status",
      "Product questions",
      "Track an order",
      "This week",
    ]);
    const track = model.columns[4];
    expect(track.kind).toBe("step");
    expect(track.to - track.from).toBeCloseTo(0.1);
    const opened = waterfall(
      [
        ...items.slice(0, -2),
        { ...items.at(-2), children: ["track", "other-small"] },
        {
          kind: "topic",
          topic_id: "other-small",
          name: "Gift cards",
          value: 0.7,
          is_new: false,
        },
        items.at(-1),
      ],
      extra,
      { expand: true },
    );
    expect(opened.columns.map((c) => c.name).slice(4, 6)).toEqual([
      "Gift cards",
      "Track an order",
    ]);
    // Both stepped out: what Others held is all accounted for.
    expect(opened.columns.at(-2).to).toBeCloseTo(70.7);
  });

  it("starts every bar at the average in pull mode, so they diverge", () => {
    const pull = [
      { kind: "start", topic_id: null, name: "Project average", value: 0.72 },
      { kind: "topic", topic_id: "a", name: "A", value: 1.5 },
      { kind: "topic", topic_id: "b", name: "B", value: -1.5 },
    ];
    const model = waterfall(pull, {
      mode: "pull",
      step_unit: "points",
      start: { label: "Project average", value: 0.72 },
    });
    const [, a, b] = model.columns;
    expect(a.from).toBeCloseTo(72);
    expect(a.to).toBeCloseTo(73.5);
    expect(b.from).toBeCloseTo(72);
    expect(b.to).toBeCloseTo(70.5);
  });
});
