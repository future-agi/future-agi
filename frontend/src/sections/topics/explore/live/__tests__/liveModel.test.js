import { describe, it, expect } from "vitest";
import { displayGroup, spatialLabels } from "../mapDisplay";
import {
  CHIP_LABELS,
  compactCount,
  featureRequest,
  liveCsv,
  liveLenses,
  liveRows,
  liveTopicPath,
  measureChoices,
  newTopicDays,
  rankedHighlights,
  reportWindow,
  scopeParams,
  shownChips,
  strongChange,
  worsened,
} from "../liveModel";
import {
  semanticCloud,
  layoutClusters,
  makeProjection,
  HOME,
  projectGroup,
} from "../../conversationLayout";

const config = {
  lenses: [
    { id: "want", name: "What users want" },
    { id: "short", enabled: false },
    { id: "did", map_only: true },
  ],
  topics_per_lens: { want: 2 },
};
const totals = { sessions: 280, matched_sessions: 280 };
const measure = {
  id: "resolution_rate",
  label: "Resolution rate",
  unit: "pct",
  higher_is_better: true,
};
const overview = {
  measure,
  totals,
  topics: [
    {
      id: "a",
      name: "=Refunds",
      sessions: 220,
      share: 220 / 280,
      measure: { value: 0.8, previous: 0.9, delta: -0.1 },
    },
    {
      id: "b",
      name: "Shipping",
      sessions: 60,
      share: 60 / 280,
      measure: { value: 0.6, previous: 0.85, delta: -0.25 },
    },
  ],
};
const changes = {
  hero_id: "highlight",
  cards: [
    {
      id: "secondary",
      kind: "cost",
      topic_id: "a",
      value: { unit: "usd" },
      series: [{ date: "2026-06-01", value: 1 }],
    },
    {
      id: "highlight",
      kind: "regression",
      title: "Shipping dropped",
      topic_id: "b",
      goal: 0.85,
      value: { unit: "pct" },
      series: [{ date: "2026-06-01", value: 0.6 }],
      marker: { name: "Version 7", at: "2026-06-01T12:00:00Z" },
    },
  ],
};
const range = reportWindow("7", Date.parse("2026-06-02T09:30:00Z"));
const scope = scopeParams({
  projectId: "p1",
  lens: "want",
  range,
  filters: [{ column_id: "user_id", text: "private-filter" }],
  compare: "prev7",
});

describe("live Topics", () => {
  it("scopes the dashboard and its catalog to the active project", () => {
    expect(liveLenses(config)).toEqual([
      {
        id: "want",
        name: "What users want",
        label: "What users want",
        count: 2,
      },
    ]);
    expect(measureChoices({ groups: [{ items: [measure] }] }, measure)).toEqual(
      [measure],
    );
    expect(scope.start).toBe("2026-05-26T09:30:00.000Z");
    expect(scope.measure).toBe("resolution_rate");
    expect(reportWindow("invalid", Date.parse(scope.end))).toEqual(range);
  });

  it("joins changes by id, and only displays a series for the selected rate", () => {
    const topics = liveRows(overview, changes);
    expect(rankedHighlights(topics, changes).map((t) => t.id)).toEqual([
      "b",
      "a",
    ]);
    expect(topics[0].daily).toEqual([]);
    expect(topics[1]).toMatchObject({
      goal: 0.85,
      headline: "Shipping dropped",
      marker: { date: "2026-06-01", label: "Version 7" },
    });
    expect(topics[1].daily).toEqual(changes.cards[1].series);
  });

  it("carries each card's kind, chip, action and explanation onto its topic", () => {
    const unmet = {
      id: "c3",
      kind: "unmet",
      chip: "no_tool",
      topic_id: "a",
      tooltip: "Users ask for it, but the agent has no tool that can do it.",
      filtered_note: "Worked out on every session",
      action: { id: "copy_request", label: "Open topic" },
      value: { unit: "pct" },
      series: [],
    };
    const [a, b] = liveRows(overview, { hero_id: null, cards: [unmet] });
    expect(a).toMatchObject({
      live: true,
      kind: "unmet",
      chip: "no_tool",
      action: { id: "copy_request", label: "Open topic" },
      tooltip: unmet.tooltip,
      filteredNote: "Worked out on every session",
      // Not a drop: no goal, series or headline of its own.
      goal: null,
      daily: [],
      headline: "=Refunds",
    });
    // A topic with no card says so, rather than borrowing another's.
    expect(b).toMatchObject({
      live: true,
      kind: null,
      chip: null,
      action: null,
      tooltip: null,
      filteredNote: null,
    });
    const [hero] = liveRows(overview, changes).filter((t) => t.id === "b");
    expect(hero).toMatchObject({
      kind: "regression",
      action: null,
      filteredNote: null,
    });
  });

  it("has no lead while the cards load, and falls back when they fail", () => {
    const topics = liveRows(overview, undefined);
    // Loading: nothing to show yet, so no guessed lead swaps out later.
    expect(rankedHighlights(topics, undefined, "resolution_rate")).toBeNull();
    // Failed (null) or empty: the page falls back to the topics themselves.
    expect(rankedHighlights(topics, null, "resolution_rate")).toEqual([]);
    expect(
      rankedHighlights(topics, { hero_id: null, cards: [] }, "resolution_rate"),
    ).toEqual([]);
    // Basic error counts never wait for cards: that read is never made.
    const basic = liveRows(overview, undefined, null, true);
    expect(
      rankedHighlights(basic, undefined, "error_share").map((t) => t.id),
    ).toEqual(["a", "b"]);
  });

  it("suppresses small cohorts, preserves split ordering and guards CSV text", () => {
    const split = {
      values: [{ v: "mobile" }, { v: "web" }],
      rows: [
        {
          topic_id: "a",
          cells: [
            { v: "web", sessions: 210, value: 0.78 },
            { v: "mobile", sessions: 10, value: 1, too_few: true },
          ],
        },
      ],
    };
    const rows = liveRows(overview, changes, split);
    expect(rows[0].cells).toEqual([
      { n: 10, value: null, tooFew: true },
      { n: 210, value: 0.78, tooFew: undefined },
    ]);
    const csv = liveCsv(
      { ...overview, splits: ["Mobile", "Web"] },
      rows,
      scope,
    );
    expect(csv).toContain("'=Refunds");
    expect(csv).toContain("80,90,-10,,78");
    expect(csv).not.toContain("private-filter");
    expect(csv).not.toContain("sample of");
  });

  it("opens scoped live actions without serializing customer filters", () => {
    const url = liveTopicPath(
      { ...scope, basic: true },
      { id: "b", goal: 0.85 },
      "fix",
    );
    expect(url).toContain("/dashboard/insights/p1/topics/want/b?");
    expect(url).not.toContain("private-filter");
    expect(
      Object.fromEntries(new URL(url, "https://example.invalid").searchParams),
    ).toMatchObject({
      goal: "0.85",
      action: "fix",
      basic: "1",
      source: "live",
      ...range,
    });
  });
});

const day = "2026-02-01";
const point = {
  id: "a",
  cluster_id: "c",
  x: 2,
  y: 0,
  z: 1,
  day: 0,
  summary: "Summary",
  outcome: "partial",
};
const map = {
  meta: { days: [day, "2026-02-02"] },
  clusters: [{ id: "c", topic_id: "c", name: "Shipping" }],
  points: [
    point,
    { ...point, id: "b", x: 4 },
    { ...point, id: "c", x: 8 },
    { ...point, id: "hidden", matches: false },
    { ...point, id: "broken", x: NaN },
    point,
  ],
};

describe("server map projection", () => {
  it("preserves real coordinate distances in place of category packing", () => {
    const model = semanticCloud(map);
    expect(model.total).toBe(3);
    const [placed] = layoutClusters(model.groups, 900, 480);
    const { points } = projectGroup(
      placed,
      makeProjection(HOME, 900, 480, false),
    );
    expect(points[2].x - points[1].x).toBeCloseTo(
      (points[1].x - points[0].x) * 2,
    );
    expect(points.every((p) => p.y === points[0].y)).toBe(true);
    expect(semanticCloud(map, 1).total).toBe(0);
  });
  it("has no synthetic fallback for missing coordinates", () => {
    expect(semanticCloud(null)).toMatchObject({ groups: [], total: 0 });
    expect(
      semanticCloud({ ...map, points: [{ ...point, x: null }] }).total,
    ).toBe(0);
  });
});

it("keeps telemetry and hides inferred resolution in Basic", () => {
  const available = measureChoices(
    {
      groups: [
        {
          items: [
            measure,
            { id: "error_share" },
            { id: "sentiment_avg" },
            { id: "attr:cost" },
          ],
        },
      ],
    },
    null,
    true,
  );
  expect(available.map((m) => m.id)).toEqual(["error_share", "attr:cost"]);
  expect(liveRows(overview, null, null, true)[0].outcomes).toBeNull();
  expect(semanticCloud(map, 1, true).total).toBe(0);
  expect(semanticCloud(map, 7, true).groups[0].points[0].outcome).toBe(
    "unclear",
  );
});

describe("overlapping map samples", () => {
  const samples = Array.from({ length: 120 }, (_, i) => ({
    id: String(i),
    x: 300,
    y: 200,
  }));
  const group = {
    topic: { name: "Refunds", id: "r" },
    spatial: true,
    points: samples,
  };
  it("spreads duplicate positions on demand without touching source geometry or identities", () => {
    const display = displayGroup(group, true);
    expect(display.overlapping).toBe(true);
    expect(display.points.map((p) => p.id)).toEqual(samples.map((p) => p.id));
    expect(new Set(display.points.map((p) => p.x)).size).toBe(120);
    expect(displayGroup(group, false).points).toEqual(samples);
    expect(samples.every((p) => p.x === 300 && p.y === 200)).toBe(true);
  });
  it("keeps callouts in the viewport and apart even for coincident groups", () => {
    const cloud = Array.from({ length: 12 }, (_, i) => ({
      ...displayGroup(group, true),
      topic: { id: String(i), name: "Repeated support conversation" },
    }));
    for (const width of [390, 920]) {
      const boxes = spatialLabels(cloud, width, 460, "11");
      expect(boxes.some((b) => b.group.topic.id === "11")).toBe(true);
      for (const [i, b] of boxes.entries()) {
        expect(b.left).toBeGreaterThanOrEqual(0);
        expect(b.left + b.w).toBeLessThanOrEqual(width);
        expect(b.top).toBeGreaterThanOrEqual(0);
        expect(b.top + 28).toBeLessThanOrEqual(460);
        if (i) expect(b.top - boxes[i - 1].top).toBeGreaterThanOrEqual(28);
      }
    }
  });
});

describe("calm topics table", () => {
  const rate = { unit: "pct", higher_is_better: true };
  it("shows a change chip only for 5 points or more on a rate", () => {
    expect(strongChange({ delta: -0.31, previous: 0.92 }, "pct")).toBe(true);
    // 85% → 80% is 5 points, whatever the float error.
    expect(strongChange({ delta: 0.8 - 0.85, previous: 0.85 }, "pct")).toBe(
      true,
    );
    expect(strongChange({ delta: -0.049, previous: 0.9 }, "pct")).toBe(false);
    expect(strongChange({ delta: 0.02, previous: 0.5 }, "pct")).toBe(false);
    expect(strongChange({ delta: null, previous: 0.5 }, "pct")).toBe(false);
    expect(strongChange({ delta: 0, previous: 0.5 }, "pct")).toBe(false);
  });
  it("shows a change chip for a tenth or more of any other measure", () => {
    expect(strongChange({ delta: 0.01, previous: 0.1 }, "usd")).toBe(true);
    expect(strongChange({ delta: 0.009, previous: 0.1 }, "usd")).toBe(false);
    expect(strongChange({ delta: 120, previous: 900 }, "ms")).toBe(true);
    expect(strongChange({ delta: 50, previous: null }, "ms")).toBe(false);
  });
  it("keeps full colour only for a strong change the wrong way", () => {
    expect(worsened({ delta: -0.31, previous: 0.92 }, rate)).toBe(true);
    expect(worsened({ delta: 0.31, previous: 0.5 }, rate)).toBe(false);
    expect(worsened({ delta: -0.02, previous: 0.9 }, rate)).toBe(false);
    expect(
      worsened(
        { delta: 0.1, previous: 0.1 },
        { unit: "pct", higher_is_better: false },
      ),
    ).toBe(true);
    // A measure with no better direction never flags a row.
    expect(
      worsened(
        { delta: -0.3, previous: 0.9 },
        { unit: "pct", higher_is_better: null },
      ),
    ).toBe(false);
  });
  it("names every chip the server sends, two at most, none unknown", () => {
    for (const id of [
      "new",
      "got_worse",
      "no_tool",
      "silent_failure",
      "no_errors",
      "expected_handoff",
      "costs_most",
      "concentrated",
      "grew",
      "fewer",
      "worth_a_look",
      "sorting",
      "from_reports",
      "from_review",
      "from_ask",
    ])
      expect(CHIP_LABELS[id]).toEqual(expect.any(String));
    expect(CHIP_LABELS.no_tool).toBe("No tool");
    expect(CHIP_LABELS.silent_failure).toBe("No errors");
    expect(shownChips(["new", "no_tool", "grew"])).toEqual(["new", "no_tool"]);
    expect(shownChips(["mystery", "new"])).toEqual(["new"]);
    expect(shownChips(["got_worse", "no_tool"], ["got_worse"])).toEqual([
      "no_tool",
    ]);
    expect(shownChips(undefined)).toEqual([]);
  });
  it("writes counts short enough for the table", () => {
    expect(compactCount(47900)).toBe("47.9k");
    expect(compactCount(184000)).toBe("184k");
    expect(compactCount(12500)).toBe("12.5k");
    expect(compactCount(508)).toBe("508");
    expect(compactCount(null)).toBe("–");
  });
});

describe("attention side cards", () => {
  it("reads a new topic's last day and its days since it appeared", () => {
    const sparkline = [
      { date: "2026-11-24", value: 0 },
      { date: "2026-11-25", value: 0 },
      { date: "2026-11-26", value: 1100 },
      { date: "2026-11-27", value: 0 },
      { date: "2026-12-01", value: 1240 },
    ];
    const { last, days } = newTopicDays(sparkline);
    expect(last).toEqual({ date: "2026-12-01", value: 1240 });
    expect(days.map((d) => d.value)).toEqual([1100, 0, 1240]);
    expect(newTopicDays([])).toEqual({ last: null, days: [] });
  });
  it("copies a feature request with the topic, the gap and its sessions", () => {
    expect(
      featureRequest({
        name: "Change delivery address",
        tooltip: "Users ask for it, but the agent has no tool that can do it.",
        sessions: 1234,
      }),
    ).toBe(
      [
        "Feature request: Change delivery address",
        "Users ask for it, but the agent has no tool that can do it.",
        "1,234 sessions in this period.",
      ].join("\n"),
    );
    expect(featureRequest({ name: "Refunds", tooltip: null })).toBe(
      "Feature request: Refunds",
    );
  });
});

it("prioritises observed errors over topic size on the first Basic sort", () => {
  const large = {
    basic: true,
    id: "a",
    sessions: 100,
    measure: { value: 0.02 },
  };
  const hurt = { basic: true, id: "b", sessions: 20, measure: { value: 0.85 } };
  expect(rankedHighlights([large, hurt], null, "error_share")).toEqual([
    hurt,
    large,
  ]);
});
