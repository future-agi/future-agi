import { describe, it, expect } from "vitest";
import { displayGroup, spatialLabels } from "../mapDisplay";
import {
  CHIP_LABELS,
  CHIP_TIPS,
  chipTip,
  compactCount,
  settledDays,
  crossesLenses,
  errorFeedRange,
  featureRequest,
  filterRefusal,
  liveCsv,
  lensCatalog,
  lensOptions,
  liveLenses,
  liveRows,
  liveSorts,
  liveTopicPath,
  measureChoices,
  measureMenu,
  overviewCall,
  viewMenu,
  newTopicDays,
  noFeelingRow,
  opensSavedWhy,
  otherRow,
  rankedHighlights,
  reportWindow,
  scopeParams,
  shownChange,
  shownChips,
  smoothPath,
  splitOrder,
  splitTone,
  strongChange,
  topicsApiCall,
  wholeDays,
  withSimulations,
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

  it("joins changes by id; only a drop or the hero sets a goal and release", () => {
    const topics = liveRows(overview, changes);
    expect(rankedHighlights(topics, changes).map((t) => t.id)).toEqual([
      "b",
      "a",
    ]);
    // A cost card's series is still the selected measure a day (the server
    // reads every card that does not count units that way), so the lead can
    // plot it. Its own figure is a cost, so it sets no goal or headline.
    expect(topics[0]).toMatchObject({
      daily: changes.cards[0].series,
      goal: null,
      marker: null,
      headline: "=Refunds",
    });
    expect(topics[1]).toMatchObject({
      goal: 0.85,
      headline: "Shipping dropped",
      marker: { date: "2026-06-01", label: "Version 7" },
    });
    expect(topics[1].daily).toEqual(changes.cards[1].series);
  });

  it("keeps a counting card's units a day out of the measure's chart", () => {
    const count = {
      id: "c1",
      kind: "regression",
      title: "Shipping: 1.4×",
      topic_id: "b",
      goal: 510,
      value: { unit: "count", now: 700, before: 500 },
      series: [
        { date: "2026-06-01", value: 900, sessions: 900 },
        { date: "2026-06-02", value: 950, sessions: 950 },
      ],
    };
    const [, shipping] = liveRows(overview, { hero_id: "c1", cards: [count] });
    // Units a day are not the measure, and a count a day is not its goal on
    // the measure; the hero reads them as its own count story ("Shipping:
    // 1.4×", units a day against goal < 510), as the design draws it.
    expect(shipping).toMatchObject({
      daily: [],
      goal: null,
      headline: "Shipping: 1.4×",
      countValue: { unit: "count", now: 700, before: 500 },
      countGoal: 510,
    });
    // When the server sends the measure a day too, the chart reads it.
    const measured = {
      ...count,
      series: count.series.map((p, i) => ({ ...p, measure: 0.5 + i / 10 })),
    };
    const [, read] = liveRows(overview, { hero_id: "c1", cards: [measured] });
    expect(read.daily).toEqual([
      { date: "2026-06-01", value: 0.5, sessions: 900 },
      { date: "2026-06-02", value: 0.6, sessions: 950 },
    ]);
  });

  // Voice's falls-short hero is a peak framed in calls a day (14.3 a day
  // against 23.1, goal 10); it was drawn as the topic's ended-badly rate.
  it("reads a hero of any kind that counts as its count story", () => {
    const peak = {
      id: "c2",
      kind: "peaks",
      title: "Shipping peaks on reschedule",
      topic_id: "b",
      goal: 10,
      value: { unit: "count", now: 14.3, before: 23.1 },
      series: [{ date: "2026-06-01", value: 15, sessions: 15 }],
    };
    const [, shipping] = liveRows(overview, { hero_id: "c2", cards: [peak] });
    expect(shipping).toMatchObject({
      headline: "Shipping peaks on reschedule",
      countValue: { unit: "count", now: 14.3, before: 23.1 },
      countGoal: 10,
      goalWhy: null,
    });
    // A count hero's goal says why, as a rate hero's does.
    const why = "the level of the week before: 10 a day";
    const [, said] = liveRows(overview, {
      hero_id: "c2",
      cards: [{ ...peak, goal_why: why }],
    });
    expect(said.goalWhy).toBe(why);
    // As a side card it keeps its own figure.
    const [, side] = liveRows(overview, { hero_id: null, cards: [peak] });
    expect(side.countValue).toBeNull();
  });

  it("gives the hero of any kind its title, series and goal on the measure", () => {
    const hero = {
      id: "c2",
      kind: "concentration",
      title: "Shipping: worst on English",
      topic_id: "b",
      goal: 0.8,
      value: { unit: "pct" },
      series: [{ date: "2026-06-01", value: 0.6 }],
      marker: { name: "Version 7", at: "2026-06-01T12:00:00Z" },
    };
    const [, shipping] = liveRows(overview, { hero_id: "c2", cards: [hero] });
    // The hero leads with the server's title, as a drop does.
    expect(shipping).toMatchObject({
      goal: 0.8,
      headline: "Shipping: worst on English",
      daily: hero.series,
      marker: { date: "2026-06-01", label: "Version 7" },
    });
    // The same card when it is not the hero says nothing of a goal, and the
    // topic's name leads it.
    const [, side] = liveRows(overview, { hero_id: null, cards: [hero] });
    expect(side).toMatchObject({
      goal: null,
      marker: null,
      headline: "Shipping",
    });
  });

  it("keeps the topic's name on a hero whose numbers are not the measure", () => {
    const cost = {
      id: "c4",
      kind: "cost",
      title: "Shipping costs the most",
      topic_id: "b",
      goal: 0.04,
      value: { unit: "usd" },
      series: [],
    };
    const [, shipping] = liveRows(overview, { hero_id: "c4", cards: [cost] });
    expect(shipping).toMatchObject({ goal: null, headline: "Shipping" });
  });

  it("carries the project's outcome words onto every row", () => {
    const words = { resolved: "Completed", escalated: "Returned" };
    const rows = liveRows({ ...overview, outcome_labels: words }, null);
    expect(rows.map((row) => row.outcomeLabels)).toEqual([words, words]);
    expect(liveRows(overview, null)[0].outcomeLabels).toBeNull();
  });

  it("carries the project's unit words, the filters and the 14 days", () => {
    const sparkline = Array.from({ length: 14 }, (_, i) => ({
      date: `2026-06-${String(i + 1).padStart(2, "0")}`,
      value: i,
    }));
    const [row] = liveRows(
      {
        ...overview,
        unit_label: { one: "run", many: "runs" },
        filters_note: "Duration > 60",
        topics: [{ ...overview.topics[0], sparkline }],
      },
      null,
      null,
      false,
      7,
    );
    expect(row.units).toEqual({ one: "run", many: "runs" });
    expect(row.filtered).toBe(true);
    // The table's days follow the period; the cards' chart keeps 14.
    expect(row.sparkline).toHaveLength(7);
    expect(row.trend).toHaveLength(14);
    const [plain] = liveRows(overview, null);
    expect(plain).toMatchObject({ units: null, filtered: false });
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
      // A note with a before keeps the change.
      noBefore: false,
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
      noBefore: false,
    });
  });

  // The server clears a card's before when the filters keep only the
  // release; the card then draws no change (overview.js dChip).
  it("marks a card whose filters keep only the release as having no before", () => {
    const only = {
      id: "c9",
      kind: "regression",
      chip: "got_worse",
      topic_id: "a",
      filtered_note: "Filtered to v2.4 only, so there is no before",
      value: { now: 0.48, before: null, delta: null, unit: "pct" },
      series: [],
    };
    const [a] = liveRows(overview, { hero_id: "c9", cards: [only] });
    expect(a).toMatchObject({
      filteredNote: only.filtered_note,
      noBefore: true,
    });
  });

  it("has no lead while the cards load, and falls back when they fail", () => {
    const topics = liveRows(overview, undefined);
    // Loading: nothing to show yet, so no guessed lead swaps out later.
    expect(rankedHighlights(topics, undefined, "resolution_rate")).toBeNull();
    // Failed or off (null): no server ranking, so the page ranks the topics
    // itself. A read with no cards ranks none: the section is not shown.
    expect(rankedHighlights(topics, null, "resolution_rate")).toBeUndefined();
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
    const csv = liveCsv({ ...overview, splits: ["Mobile", "Web"] }, rows);
    expect(csv).toContain("'=Refunds");
    expect(csv).toContain("80,90,-10,,78");
    expect(csv).not.toContain("private-filter");
    expect(csv).not.toContain("sample of");
  });

  it("copies a curl that reads the same list as JSON with the API keys", () => {
    const curl = topicsApiCall({
      project_id: "p1",
      lens: "want",
      measure: "resolution_rate",
      start: "2026-11-25T00:00:00Z",
      end: "2026-12-02T00:00:00Z",
      compare: "prev7",
      filters: [],
    });
    expect(curl).toContain("curl -X GET");
    expect(curl).toContain("/tracer/topics/overview/?project_id=p1&lens=want");
    expect(curl).toContain("measure=resolution_rate");
    expect(curl).toContain("compare=prev7");
    expect(curl).not.toContain("filters=");
    expect(curl).toContain('-H "X-Api-Key: $FI_API_KEY"');
    expect(curl).toContain('-H "X-Secret-Key: $FI_SECRET_KEY"');
  });

  it("crosses requests with failures only with both groupings on, up to 93 days", () => {
    const both = [{ id: "want" }, { id: "short" }, { id: "feel" }];
    const week = {
      start: "2026-11-25T00:00:00Z",
      end: "2026-12-02T00:00:00Z",
    };
    expect(crossesLenses(both, week)).toBe(true);
    expect(crossesLenses([{ id: "want" }], week)).toBe(false);
    expect(
      crossesLenses(both, {
        start: "2026-01-01T00:00:00Z",
        end: "2026-12-02T00:00:00Z",
      }),
    ).toBe(false);
    // A window it cannot read keeps the older heatmap.
    expect(crossesLenses(both, {})).toBe(false);
  });

  it("adds the four outcome counts, in the project's words, to the CSV", () => {
    const csv = liveCsv(
      {
        measure: { id: "resolution_rate", label: "Resolved", unit: "pct" },
        unit_label: { many: "Runs" },
        outcome_labels: { resolved: "Completed" },
      },
      [
        {
          name: "Fix CI",
          sessions: 10,
          share: 0.5,
          measure: { value: 0.6, previous: 0.7, delta: -0.1 },
          outcomes: { resolved: 6, partial: 1, escalated: 1, unresolved: 2 },
          cells: [],
        },
      ],
    );
    // The header is the first line: no title row before it.
    const [header, row] = csv.split("\n");
    expect(header.startsWith('"Topic",')).toBe(true);
    expect(csv).not.toContain("Live Topics");
    expect(header).toContain(
      '"Completed","Partly resolved","Escalated","Unresolved"',
    );
    expect(row).toBe('"Fix CI",10,50,60,70,-10,6,1,1,2');
  });

  it("ends the CSV with the sessions in none of the topics", () => {
    const source = {
      other: {
        sessions: 649,
        label: "Other",
        share: 0.63,
        users: 40,
        outcomes: { resolved: 400, unresolved: 249 },
        measure: { value: 0.6, previous: 0.5, delta: 0.1 },
      },
    };
    const split = {
      values: [{ v: "mobile" }, { v: "web" }],
      other: { cells: [{ v: "web", sessions: 600, value: 0.58 }] },
    };
    const model = { measure: overview.measure, splits: ["Mobile", "Web"] };
    const last = (options) =>
      liveCsv(model, [], otherRow(source, options)).split("\n").at(-1);
    expect(last({ split })).toBe('"Other",649,63,60,50,10,,58,400,0,0,249');
    // Basic reading has no outcomes to count.
    expect(otherRow(source, { basic: true }).outcomes).toBeNull();
    // None of them, or a read that doesn't say: no row.
    expect(otherRow({ other: { sessions: 0 } })).toBeNull();
    expect(otherRow({})).toBeNull();
  });

  it("names those who showed no feeling in the CSV, after Other", () => {
    const source = {
      other: { sessions: 3, label: "Other", share: 0.004, measure: null },
      no_feeling: { sessions: 778, share: 0.964 },
    };
    const none = noFeelingRow(source, "feel");
    const model = { measure: overview.measure, splits: [] };
    const lines = liveCsv(model, [], otherRow(source), none).split("\n");
    expect(lines.slice(1)).toEqual([
      '"Other",3,0,,,,,,,',
      '"Showed no feeling",778,96,,,,,,,',
    ]);
    // Another grouping, none of them, or a read that doesn't say: no row.
    expect(noFeelingRow(source, "want")).toBeNull();
    expect(noFeelingRow({ no_feeling: { sessions: 0 } }, "feel")).toBeNull();
    expect(noFeelingRow({}, "feel")).toBeNull();
  });

  it("calls no change strong that the server can't tell from noise", () => {
    const up = { value: 0.71, previous: 0.5, delta: 0.21 };
    expect(strongChange({ ...up, significant: true }, "pct")).toBe(true);
    expect(strongChange({ ...up, significant: false }, "pct")).toBe(false);
    // A saved report's change carries no verdict: by its size, as before.
    expect(strongChange(up, "pct")).toBe(true);
    const measure = { unit: "pct", higher_is_better: false };
    expect(worsened({ ...up, significant: false }, measure)).toBe(false);
    expect(worsened({ ...up, significant: true }, measure)).toBe(true);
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

  it("opens a saved explanation only on an unfiltered page", () => {
    const saved = { id: "b", why: { explanation_id: "e1" } };
    expect(opensSavedWhy(saved, false)).toBe(true);
    // Any filter on, dates included, starts a new one.
    expect(opensSavedWhy(saved, true)).toBe(false);
    expect(opensSavedWhy({ id: "b", why: null }, false)).toBe(false);
    expect(opensSavedWhy(undefined, false)).toBe(false);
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
  // QA: the 1,180 island drew the smallest ring (15.6 against 17.4 for 860
  // and 16.8 for 410): each was sized by its own dots' spread.
  it("keeps a suggestion's ring on the islands' one scale, not its dots' spread", () => {
    const dots = (n, spread) =>
      Array.from({ length: n }, (_, i) => ({
        id: `${spread}-${i}`,
        x: 300 + Math.cos(i) * spread,
        y: 200 + Math.sin(i) * spread,
      }));
    const island = (size, worldRadius, radius, spread) =>
      displayGroup(
        {
          topic: { id: String(size), kind: "emerging", size, worldRadius },
          spatial: true,
          radius,
          points: dots(12, spread),
        },
        false,
      ).radius;
    const big = island(1180, 0.51, 30, 4);
    const mid = island(860, 0.44, 26, 12);
    const small = island(410, 0.3, 18, 9);
    expect(big).toBe(30);
    expect(big).toBeGreaterThan(mid);
    expect(mid).toBeGreaterThan(small);
    // A topic's halo still follows its dots.
    const topic = displayGroup(
      {
        topic: { id: "t", size: 900 },
        spatial: true,
        radius: 60,
        points: dots(12, 4),
      },
      false,
    );
    expect(topic.radius).toBeLessThan(20);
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
    expect(shownChange({ delta: 0.01, previous: 0.1 }, "usd")).toBe(true);
    expect(shownChange({ delta: 0.009, previous: 0.1 }, "usd")).toBe(false);
    expect(shownChange({ delta: 120, previous: 900 }, "ms")).toBe(true);
    expect(shownChange({ delta: 50, previous: null }, "ms")).toBe(false);
    // A rate's only where it takes a colour.
    const rate = { delta: 0.2, previous: 0.5, q: 0.4, significant: false };
    expect(shownChange({ delta: 0.2, previous: 0.5 }, "pct")).toBe(true);
    expect(shownChange(rate, "pct")).toBe(false);
  });
  it("gives a colour only to a change that was tested", () => {
    const cost = { unit: "usd", higher_is_better: false };
    const twice = { delta: 0.1, previous: 0.1, significant: true };
    expect(strongChange(twice, "usd")).toBe(false);
    expect(worsened(twice, cost)).toBe(false);
    // An eval read by its mean score is written as a rate, and not tested.
    const score = { delta: -0.3, previous: 0.8, q: null, significant: false };
    expect(strongChange(score, "pct")).toBe(false);
    expect(shownChange(score, "pct")).toBe(true);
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
    expect(CHIP_LABELS.silent_failure).toBe("Few errors");
    expect(CHIP_LABELS.no_errors).toBe("Few errors");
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
  it("draws a count hero over whole days, never today's part day", () => {
    const series = [
      { date: "2026-12-18", value: 1192 },
      { date: "2026-12-19", value: 1517 },
      { date: "2026-12-20", value: 477 },
    ];
    expect(wholeDays(series, "2026-12-20").map((d) => d.value)).toEqual([
      1192, 1517,
    ]);
    // A window that ended before today keeps every day.
    expect(wholeDays(series, "2026-12-21")).toEqual(series);
    expect(wholeDays(null)).toEqual([]);
  });

  it("reads a new topic's last day and its days since it appeared", () => {
    const sparkline = [
      { date: "2026-11-24", value: 0 },
      { date: "2026-11-25", value: 0 },
      { date: "2026-11-26", value: 1100 },
      { date: "2026-11-27", value: 0 },
      { date: "2026-12-01", value: 1240 },
    ];
    const { last, days } = newTopicDays(sparkline, "2026-12-08");
    expect(last).toEqual({ date: "2026-12-01", value: 1240 });
    expect(days.map((d) => d.value)).toEqual([1100, 0, 1240]);
    expect(newTopicDays([])).toEqual({ last: null, days: [], partial: false });
  });
  it("reads today once it has any, as the card's chart runs to today", () => {
    const sparkline = [
      { date: "2026-12-16", value: 1280 },
      { date: "2026-12-17", value: 1240 },
    ];
    expect(newTopicDays(sparkline, "2026-12-17")).toEqual({
      last: { date: "2026-12-17", value: 1240 },
      days: sparkline,
      partial: true,
    });
    // A filter that keeps only today's never reads "0 on" the day before.
    const filtered = [
      { date: "2026-12-15", value: 1 },
      { date: "2026-12-16", value: 0 },
      { date: "2026-12-17", value: 66 },
    ];
    expect(newTopicDays(filtered, "2026-12-17").last).toEqual({
      date: "2026-12-17",
      value: 66,
    });
    expect(
      newTopicDays([{ date: "2026-12-16", value: 0 }], "2026-12-17").last,
    ).toBeNull();
  });
  it("leaves out today while it has none, as it is still filling up", () => {
    const sparkline = [
      { date: "2026-12-12", value: 1100 },
      { date: "2026-12-13", value: 1240 },
      { date: "2026-12-14", value: 0 },
    ];
    expect(newTopicDays(sparkline, "2026-12-14")).toEqual({
      last: { date: "2026-12-13", value: 1240 },
      days: sparkline.slice(0, 2),
      partial: false,
    });
    // First seen today: today's count is all there is, and says so.
    const today = [
      { date: "2026-12-13", value: 0 },
      { date: "2026-12-14", value: 35 },
    ];
    expect(newTopicDays(today, "2026-12-14")).toEqual({
      last: { date: "2026-12-14", value: 35 },
      days: [{ date: "2026-12-14", value: 35 }],
      partial: true,
    });
  });
  it("explains every chip a topic can show", () => {
    for (const id of [
      "new",
      "got_worse",
      "grew",
      "fewer",
      "costs_most",
      "concentrated",
    ])
      expect(CHIP_TIPS[id]).toEqual(expect.any(String));
    expect(CHIP_TIPS.new).toBe("First seen this period");
  });
  it("names the project's units in the sorting tips", () => {
    expect(chipTip("unsorted", "runs")).toBe(
      "Topics couldn't match this topic to your runs here, so it holds none: its words alone can't be compared with them. Add it again from example runs, or remove it.",
    );
    expect(chipTip("sorting", "calls")).toBe(
      "Still sorting past calls into this topic",
    );
    expect(chipTip("new", "runs")).toBe("First seen this period");
    // What a topic grew against: the ones outside it.
    expect(chipTip("grew", "runs")).toMatch(/compared with the other runs$/);
    expect(chipTip("fewer")).toMatch(/compared with the other sessions$/);
    expect(chipTip("nope")).toBeNull();
  });
  it("leaves today off a topic's chart while it holds nothing yet", () => {
    const days = [
      { date: "2026-12-18", sessions: 1801 },
      { date: "2026-12-19", sessions: 0 },
    ];
    expect(settledDays(days, "2026-12-19")).toEqual([days[0]]);
    const started = [days[0], { date: "2026-12-19", sessions: 4 }];
    expect(settledDays(started, "2026-12-19")).toEqual(started);
    // A past empty day stays: it is a real reading of none.
    expect(settledDays(days, "2026-12-20")).toEqual(days);
    expect(settledDays(undefined)).toEqual([]);
  });
  it("copies a feature request as the design words it: who asked, how many went unresolved, no tool", () => {
    expect(
      featureRequest(
        {
          name: "Change delivery address",
          tooltip:
            "Users ask for it, but the agent has no tool that can do it.",
          sessions: 3410,
          outcomes: { resolved: 120, unresolved: 3001 },
        },
        { days: 7 },
      ),
    ).toBe(
      "3,410 sessions asked for “Change delivery address” this week and the AI could not do it (88% unresolved). The agent has no tool for it.",
    );
    // No outcomes (a basic read): no share, and no session text either way.
    expect(featureRequest({ name: "Refunds", sessions: 40 })).toBe(
      "40 sessions asked for “Refunds” in this period. The agent has no tool for it.",
    );
  });
  it("counts a feature request in the project's own unit", () => {
    expect(
      featureRequest({
        name: "Fix CI",
        tooltip: null,
        sessions: 60,
        outcomes: { unresolved: 30 },
        units: { one: "run", many: "runs" },
      }),
    ).toBe(
      "60 runs asked for “Fix CI” in this period and the AI could not do it (50% unresolved). The agent has no tool for it.",
    );
    // No unit from the server: sessions.
    expect(featureRequest({ name: "CI", sessions: 60 })).toContain(
      "60 sessions asked for “CI”",
    );
  });
  it("words a row's week and a Fix first row's unresolved share", () => {
    // A list row carries its period; a Fix first row its unresolved count.
    expect(
      featureRequest({
        name: "Change delivery address",
        sessions: 3410,
        unresolved: 3001,
        periodDays: 7,
      }),
    ).toBe(
      "3,410 sessions asked for “Change delivery address” this week and the AI could not do it (88% unresolved). The agent has no tool for it.",
    );
  });
});

describe("live split columns", () => {
  it("reads versions oldest to newest, other values after them", () => {
    expect(splitOrder(["v2.4", "v2.3", "Other"])).toEqual([1, 0, 2]);
    expect(splitOrder(["v2.10", "v2.9", "Not set"])).toEqual([1, 0, 2]);
    // Not versions: the server's order stays.
    expect(splitOrder(["web", "mobile"])).toEqual([0, 1]);
    expect(splitOrder(["v1"])).toEqual([0]);
    expect(splitOrder([])).toEqual([]);
  });
  it("colours a group better, same or worse than its topic overall", () => {
    const rate = { unit: "pct", higher_is_better: true };
    expect(splitTone(0.56, 0.61, rate)).toEqual({
      tone: "worse",
      level: expect.closeTo(0.5, 5),
    });
    expect(splitTone(0.9, 0.61, rate)).toEqual({ tone: "better", level: 1 });
    expect(splitTone(0.605, 0.61, rate)).toEqual({ tone: "same", level: 0 });
    // Lower is better: more is worse.
    expect(
      splitTone(0.2, 0.1, { unit: "pct", higher_is_better: false }).tone,
    ).toBe("worse");
    // Any other measure compares by a share of the value.
    expect(
      splitTone(0.08, 0.05, { unit: "usd", higher_is_better: false }),
    ).toEqual({ tone: "worse", level: 1 });
    expect(
      splitTone(0.0505, 0.05, { unit: "usd", higher_is_better: false }).tone,
    ).toBe("same");
    expect(splitTone(null, 0.61, rate)).toBeNull();
    expect(
      splitTone(0.5, 0.61, { unit: "pct", higher_is_better: null }),
    ).toBeNull();
  });
});

describe("smooth chart line", () => {
  const points = [
    [0, 10],
    [10, 0],
    [20, 0],
    [30, 10],
  ];
  it("passes through every reading", () => {
    const path = smoothPath(points);
    expect(path.startsWith("M0,10")).toBe(true);
    for (const point of ["10,0", "20,0", "30,10"])
      expect(path).toContain(` ${point}`);
    expect(path.match(/ C/g)).toHaveLength(3);
  });
  it("never overshoots a flat stretch", () => {
    // The middle segment, from 10,0 to 20,0, stays on y = 0.
    expect(smoothPath(points, 1, 2)).toBe("M10,0 C13.33,0 16.67,0 20,0");
  });
  it("draws a single point as a start only", () => {
    expect(smoothPath(points, 3, 3)).toBe("M30,10");
    expect(smoothPath([])).toBe("");
  });
});

describe("the toolbar's menus", () => {
  it("says what each grouping holds and how many topics it has, or that it is sorting", () => {
    const config = {
      unit_label: { one: "run", many: "runs" },
      lenses: [{ id: "want" }, { id: "plan", sorting: { done: 1, total: 4 } }],
    };
    const options = lensOptions(
      [
        { id: "want", name: "What users want", count: 12 },
        { id: "short", name: "Where AI falls short", count: 1 },
        { id: "plan", name: "Plan tier", count: null },
        { id: "feel", name: "How users feel", count: 3 },
      ],
      config,
    );
    expect(options.map((o) => [o.detail, o.count])).toEqual([
      ["Groups every run by what the user came to do", "12 topics"],
      [
        "Groups runs by the way the AI fell short; runs with no problem are left out",
        "1 topic",
      ],
      ["Your grouping: by plan tier", "Sorting"],
      // Its page lists the requests by feeling: "3 topics" named none of them.
      ["Groups every run by how the user felt at the end", null],
    ]);
  });

  it("offers no feeling's share on How users feel, whose rows are the feelings", () => {
    const catalog = {
      groups: [
        {
          label: "How users feel",
          items: [{ id: "frustrated_share" }, { id: "satisfied_share" }],
        },
        { label: "This grouping", items: [{ id: "resolution_rate" }] },
      ],
    };
    expect(lensCatalog(catalog, "feel").groups).toEqual([
      { label: "This grouping", items: [{ id: "resolution_rate" }] },
    ]);
    expect(lensCatalog(catalog, "want")).toEqual(catalog);
  });

  it("lists Ended badly only on Where AI falls short, as the design does", () => {
    const catalog = {
      default: "resolution_rate",
      groups: [
        {
          label: "Built in",
          items: [{ id: "resolution_rate" }, { id: "ended_badly" }],
        },
      ],
    };
    const ids = (lens) => {
      const [group] = lensCatalog(catalog, lens).groups;
      return group.items.map((item) => item.id);
    };
    expect(ids("want")).toEqual(["resolution_rate"]);
    expect(ids("feel")).toEqual(["resolution_rate"]);
    expect(ids("short")).toEqual(["resolution_rate", "ended_badly"]);
  });

  it("describes the Heatmap as requests against failures where it crosses them", () => {
    const options = [{ id: "matrix", label: "Heatmap" }];
    const words = { one: "session", many: "sessions" };
    const [, plain] = viewMenu(options, words);
    expect(plain.detail).toBe("Sessions per topic, day by day");
    const [, crossed] = viewMenu(options, words, false, true);
    expect(crossed.detail).toBe(
      "What users want (rows) against where the AI fell short (columns)",
    );
  });

  it("lists the views under See your topics and Explore, by card title", () => {
    const menu = viewMenu(
      [
        { id: "bars", label: "Outcome bars" },
        { id: "matrix", label: "Heatmap" },
        { id: "moved", label: "What moved" },
        { id: "spend", label: "Spend" },
      ],
      { one: "call", many: "calls" },
      true,
    );
    expect(menu.map((o) => o.group ?? o.label)).toEqual([
      "See your topics",
      "Outcome bars",
      "Heatmap",
      "Explore",
      "What moved this week",
      "Where call time goes",
    ]);
    expect(menu[2].detail).toBe("Calls per topic, day by day");
    // With both groupings on, the heatmap is requests × failures.
    const crossed = viewMenu(
      [{ id: "matrix", label: "Heatmap" }],
      { one: "session", many: "sessions" },
      false,
      true,
    );
    expect(crossed[1]).toMatchObject({
      id: "matrix",
      label: "Requests × failures",
      detail:
        "What users want (rows) against where the AI fell short (columns)",
    });
    expect(menu[4]).toMatchObject({
      id: "moved",
      icon: "solar:sort-vertical-linear",
      detail: "Step bars: each topic’s share of the change",
    });
  });

  it("groups the measures under the catalog's headings, with what each reads", () => {
    const catalog = {
      groups: [
        {
          label: "This grouping",
          items: [{ id: "ended_badly", hint: "Escalated or unresolved" }],
        },
        { label: "Detected from behaviour", items: [{ id: "signal_reasked" }] },
        { label: "Attributes", items: [{ id: "attr:cost" }] },
      ],
    };
    expect(measureMenu(catalog).map((o) => o.group ?? o.id)).toEqual([
      "This grouping",
      "ended_badly",
      "Detected from behaviour",
      "signal_reasked",
      "Attributes",
      "attr:cost",
    ]);
    expect(measureMenu(catalog)[1].detail).toBe("Escalated or unresolved");
    // Basic reads keep what they can read, and drop an emptied heading.
    expect(measureMenu(catalog, true).map((o) => o.group ?? o.id)).toEqual([
      "Attributes",
      "attr:cost",
    ]);
  });

  it("names each sort by the measure and the compare", () => {
    const resolution = { label: "Resolution rate", higher_is_better: true };
    const labels = (args) => liveSorts(args).map((s) => s.label);
    expect(
      labels({
        measure: resolution,
        compare: { id: "prev7" },
        words: { many: "sessions" },
        unresolved: "Unresolved",
      }),
    ).toEqual([
      "Most sessions",
      "Most unresolved sessions",
      "Lowest resolution rate",
      "Biggest drop vs last week",
      "Name A–Z",
    ]);
    const ended = { label: "Ended badly", higher_is_better: false };
    expect(
      labels({
        measure: ended,
        compare: { id: "release:x", label: "Before v2.4" },
        words: { many: "runs" },
        unresolved: "Failed",
      }),
    ).toEqual([
      "Most runs",
      "Most failed runs",
      "Highest ended badly",
      "Biggest rise vs before v2.4",
      "Name A–Z",
    ]);
    // With no compare there is no change to sort by.
    const none = liveSorts({ measure: resolution, compare: { id: "none" } });
    expect(none.find((s) => s.id === "change").disabled).toBe(true);
  });

  // The design's Copy API call: GET /v1/projects/<project>/topics with a
  // relative range, so the command reads the latest list whenever it runs.
  const listParams = {
    project_id: "p1",
    lens: "want",
    measure: "resolution_rate",
    start: "2026-12-09T14:00:00.000Z",
    end: "2026-12-16T14:00:00.000Z",
    filters: [],
    compare: "prev7",
    sort: "sessions",
    with_why: 0,
    daily_measure: 1,
  };

  it("copies the public Topics read with the period as a relative range", () => {
    const call = overviewCall(listParams, "https://api.example.com/", "7");
    expect(call).toBe(
      'curl -H "X-Api-Key: $FI_API_KEY" -H "X-Secret-Key: $FI_SECRET_KEY" ' +
        '"https://api.example.com/tracer/v1/projects/p1/topics/?lens=want' +
        '&measure=resolution_rate&compare=prev7&sort=sessions&range=7d"',
    );
    expect(overviewCall(listParams, "", "30")).toContain("range=30d");
  });

  it("keeps a calendar day's own window and the filters on screen", () => {
    const filters = [
      { column_id: "model", filter_config: { filter_op: "in" } },
    ];
    const call = overviewCall({ ...listParams, filters }, "", "today");
    expect(call).toContain('"/tracer/v1/projects/p1/topics/?lens=want');
    expect(call).toContain("start=2026-12-09T14%3A00%3A00.000Z");
    expect(call).toContain("end=2026-12-16T14%3A00%3A00.000Z");
    const sent = encodeURIComponent(JSON.stringify(filters));
    expect(call).toContain(`filters=${sent}`);
    expect(call).not.toContain("range=");
    expect(call).not.toContain("project_id=");
    expect(call).not.toContain("with_why");
    expect(call).not.toContain("daily_measure");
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

describe("withSimulations", () => {
  const ranked = [{ id: "a" }, { id: "b" }];
  const tried = { topic_id: "b", with_fix: 0.88, was: 0.61 };

  it("puts what Simulate found on its topic's card", () => {
    expect(withSimulations(ranked, [tried])).toEqual([
      { id: "a" },
      { id: "b", simulation: tried },
    ]);
  });

  it("puts none there that was found on another topic's cases", () => {
    const through = { ...tried, through: "Prompt generation" };
    expect(withSimulations(ranked, [through])).toEqual(ranked);
  });

  it("keeps the cards as they are with no result, or while they load", () => {
    expect(withSimulations(ranked, [])).toBe(ranked);
    expect(withSimulations(ranked, undefined)).toBe(ranked);
    expect(withSimulations(null, [tried])).toBeNull();
    expect(withSimulations(undefined, [tried])).toBeUndefined();
  });
});

describe("errorFeedRange", () => {
  it("opens Error Feed on the shortest of its ranges that holds the period", () => {
    expect(errorFeedRange(1)).toBe("1");
    expect(errorFeedRange(7)).toBe("7");
    expect(errorFeedRange(14)).toBe("14");
    expect(errorFeedRange(30)).toBe("30");
    expect(errorFeedRange(31)).toBe("90");
    expect(errorFeedRange(180)).toBe("");
  });
});

// A filtered read the server refused showed only the generic "Could not
// read live topics", never why.
describe("filterRefusal", () => {
  it("gives the server's reason for filters it refused", () => {
    const slow =
      "These filters took too long to read. Narrow them and try again.";
    expect(
      filterRefusal({
        statusCode: 400,
        code: "filters_unreadable",
        message: slow,
      }),
    ).toBe(slow);
    expect(
      filterRefusal({ code: "filters_unavailable", detail: ` ${slow} ` }),
    ).toBe(slow);
  });

  it("keeps the plain title for any other failure", () => {
    expect(filterRefusal({ statusCode: 500, message: "boom" })).toBeNull();
    expect(filterRefusal(null)).toBeNull();
    expect(filterRefusal({ code: "filters_unreadable" })).toBeNull();
  });
});
