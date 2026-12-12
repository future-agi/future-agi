import { describe, it, expect } from "vitest";
import { displayGroup, spatialLabels } from "../mapDisplay";
import {
  liveCsv,
  liveLenses,
  liveRows,
  liveTopicPath,
  measureChoices,
  rankedHighlights,
  reportWindow,
  scopeParams,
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
