import { describe, expect, it } from "vitest";
import {
  OTHER_NAME,
  blockedSuggestions,
  position,
  rowsWithoutSplitKey,
  scopeLine,
  splitNotes,
  splitRows,
  splitScale,
  valueKey,
} from "../splitView";

// Split view reads the server's split (E14) as it is: which value is worse
// or better, which row is quiet, and the order of the rows.

const RATE = { id: "resolution_rate", unit: "pct", higher_is_better: true };
const values = [
  { v: "v2.4", label: "v2.4", sessions: 400, is_other: false },
  { v: "v2.3", label: "v2.3", sessions: 300, is_other: false },
  { v: "__other__", label: "Other", sessions: 50, is_other: true },
  { v: "__unset__", label: "Not set", sessions: 20, is_unset: true },
];
const breakdown = {
  property: { key: "prompt_version", label: "Prompt Version", kind: "enum" },
  note: null,
  values,
  sessions_total: 770,
  rows: [
    {
      topic_id: "refunds",
      sessions: 500,
      value: 0.7,
      gap: -0.3,
      gap_label: "↓30",
      quiet: false,
      cells: [
        { v: "v2.4", sessions: 250, value: 0.55, worse: true },
        { v: "v2.3", sessions: 200, value: 0.85, better: false },
        { v: "__other__", sessions: 50, value: 0.9 },
      ],
    },
    {
      topic_id: "orders",
      sessions: 270,
      value: 0.9,
      gap: null,
      gap_label: "3-point spread",
      quiet: true,
      cells: [
        { v: "v2.4", sessions: 150, value: 0.89 },
        { v: "v2.3", sessions: 100, value: 0.92 },
        { v: "__unset__", sessions: 20, value: null, too_few: true },
      ],
    },
    { topic_id: "hidden", sessions: 10, value: 0.5, quiet: true, cells: [] },
  ],
};
const topics = [
  { id: "orders", name: "Track an order" },
  { id: "refunds", name: "Refunds" },
];

describe("splitRows", () => {
  it("keeps the server's order and joins only the topics shown", () => {
    const rows = splitRows(breakdown, topics, RATE);
    expect(rows.map((row) => row.topic.name)).toEqual([
      "Refunds",
      "Track an order",
    ]);
  });

  it("reads the worse value from the server and the rest of its topic", () => {
    const [refunds, orders] = splitRows(breakdown, topics, RATE);
    expect(refunds.quiet).toBe(false);
    expect(refunds.worst.name).toBe("v2.4");
    expect(refunds.gapLabel).toBe("↓30");
    // The rest of Refunds: v2.3 and the fold, weighted by sessions.
    expect(refunds.worst.rest).toBeCloseTo((0.85 * 200 + 0.9 * 50) / 250);
    expect(refunds.worst.gap).toBeLessThan(0);
    expect(orders.quiet).toBe(true);
    expect(orders.worst).toBeNull();
    expect(orders.gapLabel).toBe("3-point spread");
  });

  it("weighs the rest by the sessions with a value, not all of them", () => {
    const cells = [
      { v: "v2.4", sessions: 250, measured: 40, value: 0.6, worse: true },
      { v: "v2.3", sessions: 200, measured: 30, value: 0.2 },
      { v: "__other__", sessions: 5000, measured: 10, value: 0.6 },
    ];
    const [refunds] = splitRows(
      { ...breakdown, rows: [{ ...breakdown.rows[0], cells }] },
      topics,
      { ...RATE, higher_is_better: false },
    );
    expect(refunds.worst.rest).toBeCloseTo((0.2 * 30 + 0.6 * 10) / 40);
    expect(refunds.worst.gap).toBeCloseTo(-0.3);
  });

  it("names the fold and marks the specials, never as worse", () => {
    const [refunds, orders] = splitRows(breakdown, topics, RATE);
    const fold = refunds.cells.find((cell) => cell.other);
    expect(fold.name).toBe(OTHER_NAME);
    expect(fold.worse).toBe(false);
    const unset = orders.cells.find((cell) => cell.unset);
    expect(unset.name).toBe("Not set");
    expect(unset.value).toBeNull();
    expect(unset.tooFew).toBe(true);
  });

  it("orients the gap by the measure's better direction", () => {
    const cost = {
      id: "cost_per_session",
      unit: "usd",
      higher_is_better: false,
    };
    const read = {
      ...breakdown,
      rows: [
        {
          topic_id: "refunds",
          sessions: 200,
          value: 0.03,
          gap_label: "↓50%",
          quiet: false,
          cells: [
            { v: "v2.4", sessions: 100, value: 0.04, worse: true },
            { v: "v2.3", sessions: 100, value: 0.02 },
          ],
        },
      ],
    };
    const [row] = splitRows(read, topics, cost);
    // Twice the cost of the rest reads as 100% worse.
    expect(row.worst.gap).toBeCloseTo(-1);
  });
});

describe("splitScale", () => {
  it("keeps rates on one 0-100% axis", () => {
    expect(splitScale([], "pct")).toEqual({
      lo: 0,
      hi: 1,
      ticks: [0, 0.2, 0.4, 0.6, 0.8, 1],
    });
  });

  it("spans other measures' values with round ticks", () => {
    const rows = [{ cells: [{ value: 120 }, { value: 480 }, { value: null }] }];
    const scale = splitScale(rows, "ms");
    expect(scale.lo).toBeLessThan(120);
    expect(scale.hi).toBeGreaterThan(480);
    expect(scale.ticks.length).toBeGreaterThan(1);
    expect(scale.ticks.every((tick) => tick % 50 === 0)).toBe(true);
  });

  it("places a value along the axis", () => {
    expect(position(0.5, { lo: 0, hi: 1 })).toBe(50);
    expect(position(2, { lo: 0, hi: 1 })).toBe(100);
  });
});

describe("valueKey", () => {
  it("gives two to five values a shape each, the fold a ring", () => {
    const key = valueKey(breakdown);
    expect(key.marked).toBe(true);
    expect(key.items.map((item) => [item.name, item.shape])).toEqual([
      ["v2.4", "circle"],
      ["v2.3", "square"],
      ["Not set", "diamond"],
    ]);
    expect(key.fold).toBe(true);
  });

  it("shares one mark among more than five values", () => {
    const many = Array.from({ length: 6 }, (_, i) => ({
      v: `v${i}`,
      label: `v${i}`,
    }));
    expect(valueKey({ values: many })).toMatchObject({
      marked: false,
      items: [],
      fold: false,
    });
  });
});

describe("splitNotes", () => {
  it("says how a number attribute is cut", () => {
    expect(
      splitNotes({ property: { kind: "buckets" }, values: [], note: null }),
    ).toEqual(["Number attribute, split at its quartiles."]);
  });

  it("names the fold as the view does, keeping the server's other notes", () => {
    const notes = splitNotes({
      property: { kind: "topN", distinct: 1240 },
      values,
      note: "Filtered to 2 values of Plan tier. Top 10 of 1,240 values · rest in Other",
    });
    expect(notes).toEqual([
      "Filtered to 2 values of Plan tier.",
      `Top 2 of 1,240 values. The rest are grouped as ${OTHER_NAME}.`,
    ]);
  });
});

describe("scopeLine", () => {
  it("reads the filtered sessions and how many filters", () => {
    const units = { one: "session", many: "sessions" };
    const line = scopeLine({ ...breakdown, sessions_total: 12400 }, 2, units);
    expect(`${line.count}${line.text}`).toBe("12,400 sessions · 2 filters");
    expect(line.tip).toMatch(/inside the filter/);
  });

  it("is none without filters", () => {
    expect(scopeLine(breakdown, 0)).toBeNull();
  });

  it("says how many values a filter on the split's key kept", () => {
    const units = { one: "session", many: "sessions" };
    const line = scopeLine(breakdown, 1, units, true);
    // v2.4 and v2.3; Other and Not set are not values.
    expect(line.tip).toMatch(/Filtered to 2 values of Prompt Version\.$/);
  });
});

describe("a blocked split's ways on", () => {
  it("offers up to three other splits", () => {
    const blocked = {
      suggestions: [
        { key: "model", label: "Model" },
        { key: "a", label: "A" },
        { key: "b", label: "B" },
        { key: "c", label: "C" },
      ],
    };
    expect(blockedSuggestions(blocked, "model").map((s) => s.key)).toEqual([
      "a",
      "b",
      "c",
    ]);
  });

  it("removes the filters on the split key and its aliases only", () => {
    const rows = [
      { field: "provider", value: ["openai"] },
      { field: "model", value: ["gpt-5.1-mini"] },
      { field: "latency", value: "2000" },
    ];
    expect(rowsWithoutSplitKey(rows, "model")).toEqual([
      { field: "latency", value: "2000" },
    ]);
  });
});
