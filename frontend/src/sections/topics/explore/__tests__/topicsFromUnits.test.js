import { describe, expect, it, vi } from "vitest";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import unitsFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_units.json";

// compare.js also holds the baseline hook; nothing here reads.
vi.mock("src/utils/axios", () => ({
  default: {},
  readQuery: vi.fn(),
  endpoints: { project: {} },
}));
vi.mock("../../topicsExploreFlag", () => ({
  useTopicsExploreEnabled: () => false,
}));

import {
  baselineFromOverview,
  baselineFromRun,
  compareOverview,
} from "../compare";
import { sampleOf, topicsOverview } from "../topicsFromInsights";
import { quantile, topicsFromUnits, unitFacts } from "../topicsFromUnits";
import { unitsFromRun } from "./fixtures/unitsFromRun";

const configs = configsFixture.result.configs;
const run = runFixture.result;
const failures = configs.find((c) => c.id === run.config_id);
const units = unitsFromRun(run);
const stats = Object.fromEntries(
  run.result.categories.map((c) => [c.id, c.stats]),
);
const byId = (topics) => Object.fromEntries(topics.map((t) => [t.id, t]));
const sum = (values) => values.reduce((a, b) => a + b, 0);
const OUTCOMES = ["resolved", "partial", "escalated", "unresolved"];

const TOP = "a55e9078defc";
const SUPPORT = "3ffe0720fc9b";
const POLICY = "ea1800426229";
const ERRORS_SUB = "b84f080935f0";
const FACTS_SUB = "e6baf6f113b5";

const withoutOutcome = (u) => ({
  ...u,
  facets: { ...u.facets, outcome: undefined },
});

// Every "check back later" session, plus the first two of another sub-topic
// (one unclear, one resolved).
const sliceIds = [
  ...units
    .filter((u) => u.sub_category_id === ERRORS_SUB)
    .map((u) => u.unit_id),
  `${FACTS_SUB}-0`,
  `${FACTS_SUB}-1`,
];

describe("topicsFromUnits on every session of the run", () => {
  const overview = topicsFromUnits("short", failures, run, units);

  it("matches the run's totals", () => {
    const totals = run.result.totals;
    expect(units).toHaveLength(totals.count);
    expect(overview.subset).toBeNull();
    expect(overview.totals.sessions).toBe(totals.count);
    expect(overview.totals.facts.outcomes).toEqual({
      resolved: 31,
      partial: 7,
      escalated: 2,
      // Unresolved and abandoned.
      unresolved: 27,
    });
    expect(overview.totals.facts.error_share).toBeCloseTo(totals.error_rate);
    expect(overview.totals.facts.sentiment.avg).toBeCloseTo(
      totals.sentiment,
      2,
    );
    expect(overview.totals.facts.attributes.asked_for_human.rate).toBeCloseTo(
      totals.attributes.asked_for_human.rate,
    );
    expect(
      overview.totals.facts.daily.map((d) => [d.date, d.sessions]),
    ).toEqual(Object.entries(totals.daily));
    expect(overview.other.sessions).toBe(0);
  });

  it("measures how often sessions ended badly on the falls-short lens", () => {
    expect(overview.measure).toEqual({
      id: "ended_badly",
      label: "Ended badly",
      unit: "pct",
      higher_is_better: false,
    });
    // Escalated + unresolved + abandoned.
    expect(overview.totals.measure.value).toBeCloseTo(29 / 73);
    expect(byId(overview.topics)[TOP].measure.value).toBeCloseTo(3 / 30);
  });

  it("gives the same topics as the report's own stats", () => {
    const fromStats = topicsOverview("short", failures, run);
    const resolution = topicsFromUnits("short", failures, run, units, {
      measureId: "resolution_rate",
    });
    expect(resolution.sample).toEqual(fromStats.sample);
    expect(resolution.topics.map((t) => [t.id, t.sessions])).toEqual(
      fromStats.topics.map((t) => [t.id, t.sessions]),
    );
    resolution.topics.forEach((topic, i) => {
      const expected = fromStats.topics[i];
      expect(topic.share).toBeCloseTo(expected.share);
      expect(topic.outcomes).toEqual(expected.outcomes);
      expect(topic.measure.value).toBeCloseTo(expected.measure.value);
      expect(topic.sparkline).toEqual(expected.sparkline);
      expect(topic.facts.error_share).toBeCloseTo(stats[topic.id].error_rate);
      expect(topic.facts.sentiment.avg).toBeCloseTo(
        stats[topic.id].sentiment,
        2,
      );
      expect(topic.facts.attributes.asked_for_human.rate).toBeCloseTo(
        stats[topic.id].attributes.asked_for_human.rate,
      );
    });
  });

  it("rolls sub-topics up into their topic", () => {
    const subs = run.result.categories.filter((c) => c.level === 2);
    overview.topics.forEach((topic) => {
      const expected = subs.filter((c) => c.parent_id === topic.id);
      expect(topic.children.map((c) => c.id).sort()).toEqual(
        expected.map((c) => c.id).sort(),
      );
      expect(sum(topic.children.map((c) => c.sessions))).toBe(topic.sessions);
      OUTCOMES.forEach((key) =>
        expect(sum(topic.children.map((c) => c.outcomes[key]))).toBe(
          topic.outcomes[key],
        ),
      );
      topic.children.forEach((child) => {
        expect(child).toMatchObject({
          parent_id: topic.id,
          level: 2,
          sessions: stats[child.id].count,
        });
        // A sub-topic's share is of all sessions, as in the report.
        expect(child.share).toBeCloseTo(stats[child.id].share);
        expect(child.facts.latency.p50).toBe(stats[child.id].latency_ms);
      });
    });
    expect(byId(overview.topics)[TOP].children.map((c) => c.id)).toEqual([
      FACTS_SUB,
      "5afc03803a16",
    ]);
  });
});

describe("topicsFromUnits on units as the endpoint sends them", () => {
  const overview = topicsFromUnits(
    "short",
    failures,
    run,
    unitsFixture.result.units,
  );

  it("reads outcomes, metrics, sentiment and days from each unit", () => {
    expect(overview.totals.sessions).toBe(3);
    const [top, ...rest] = overview.topics;
    expect(top.id).toBe(TOP);
    rest.forEach((topic) => expect(topic.sessions).toBe(0));
    expect(top).toMatchObject({
      sessions: 3,
      share: 1,
      outcomes: { resolved: 2, partial: 1, escalated: 0, unresolved: 0 },
      measure: { value: 0 },
    });
    expect(top.children.map((c) => [c.id, c.sessions])).toEqual([
      [FACTS_SUB, 2],
      ["5afc03803a16", 1],
    ]);
    expect(top.facts.latency.p50).toBe(2006.5);
    expect(top.facts.sentiment).toMatchObject({ negative: 1, positive: 2 });
    expect(top.facts.error_share).toBe(0);
    expect(top.facts.attributes.asked_for_human.rate).toBe(0);
    expect(top.facts.daily).toEqual([
      { date: "2026-10-09", sessions: 3, resolution: 2 / 3 },
    ]);
  });
});

describe("topicsFromUnits on a subset", () => {
  const overview = topicsFromUnits("short", failures, run, units, {
    unitIds: new Set(sliceIds),
  });

  it("counts only the matched sessions and keeps the run's sample", () => {
    expect(overview.subset).toEqual({ matched: 10, total: 73 });
    expect(overview.sample).toEqual(sampleOf(failures, run));
    expect(overview.totals.sessions).toBe(10);
    // Topics with no matched session are left out.
    expect(overview.topics.map((t) => [t.id, t.sessions])).toEqual([
      [SUPPORT, 8],
      [TOP, 2],
    ]);
  });

  it("rescales every number to the matched sessions", () => {
    const { [SUPPORT]: support, [TOP]: top } = byId(overview.topics);
    expect(support.share).toBeCloseTo(0.8);
    expect(support.outcomes).toEqual({
      resolved: 0,
      partial: 0,
      escalated: 0,
      unresolved: 8,
    });
    expect(support.measure.value).toBe(1);
    expect(support.facts.error_share).toBe(1);
    expect(support.facts.latency.p50).toBe(stats[ERRORS_SUB].latency_ms);
    expect(support.children.map((c) => [c.id, c.sessions])).toEqual([
      [ERRORS_SUB, 8],
    ]);
    expect(support.children[0].share).toBeCloseTo(0.8);

    expect(top.share).toBeCloseTo(0.2);
    expect(top.outcomes.resolved).toBe(1);
    expect(top.measure.value).toBe(0);

    const { facts } = overview.totals;
    expect(facts.error_share).toBeCloseTo(0.8);
    expect(facts.outcomes.unresolved).toBe(8);
    expect(overview.totals.measure.value).toBeCloseTo(0.8);
    expect(facts.daily).toEqual([
      { date: "2026-10-09", sessions: 2, resolution: 0.5 },
      { date: "2026-10-13", sessions: 8, resolution: 0 },
    ]);
  });

  it("takes the ids as an array too", () => {
    const again = topicsFromUnits("short", failures, run, units, {
      unitIds: sliceIds,
    });
    expect(again.totals.sessions).toBe(10);
  });
});

describe("missing outcomes", () => {
  it("fall back to share-only topics when the run records none", () => {
    const overview = topicsFromUnits(
      "short",
      failures,
      run,
      units.map(withoutOutcome),
    );
    overview.topics.forEach((topic) => {
      expect(topic.outcomes).toBeNull();
      expect(topic.measure.value).toBeNull();
      expect(topic.share).toBeGreaterThan(0);
    });
    expect(overview.totals.measure.value).toBeNull();
    expect(overview.totals.facts.daily[0].resolution).toBeNull();
  });

  it("count a single session with no outcome as unclear", () => {
    const overview = topicsFromUnits(
      "short",
      failures,
      run,
      units.map((u) =>
        u.unit_id === `${FACTS_SUB}-1` ? withoutOutcome(u) : u,
      ),
      { measureId: "resolution_rate" },
    );
    const top = byId(overview.topics)[TOP];
    expect(top.sessions).toBe(30);
    expect(top.outcomes.resolved).toBe(15);
    expect(top.measure.value).toBeCloseTo(15 / 30);
  });

  it("are decided on the whole run, so a filter keeps the outcome bars", () => {
    const ids = units
      .filter((u) => u.sub_category_id === ERRORS_SUB)
      .map((u) => u.unit_id);
    const overview = topicsFromUnits(
      "short",
      failures,
      run,
      units.map((u) => (ids.includes(u.unit_id) ? withoutOutcome(u) : u)),
      { unitIds: ids },
    );
    expect(overview.topics[0].outcomes).toEqual({
      resolved: 0,
      partial: 0,
      escalated: 0,
      unresolved: 0,
    });
  });
});

describe("unitFacts", () => {
  const unit = (metrics = {}, facets = {}) => ({ metrics, facets });

  it("gives latency quartiles over sessions with a reading", () => {
    const facts = unitFacts(
      [100, 400, 200, 300, 0, null].map((latency_ms) => unit({ latency_ms })),
    );
    expect(facts.latency.p50).toBe(250);
    expect(facts.latency.p95).toBeCloseTo(385);
    expect(unitFacts([unit()]).latency).toEqual({ p50: null, p95: null });
  });

  it("interpolates quantiles like the report's median", () => {
    expect(quantile([1, 2, 3], 0.5)).toBe(2);
    expect(quantile([1, 2, 3, 4], 0.5)).toBe(2.5);
    expect(quantile([7], 0.95)).toBe(7);
    expect(quantile([], 0.5)).toBeNull();
  });

  it("totals cost and divides it over every session", () => {
    const facts = unitFacts([
      unit({ cost: 0.01 }),
      unit({ cost: 0.03 }),
      unit(),
    ]);
    expect(facts.cost.total).toBeCloseTo(0.04);
    expect(facts.cost.per_session).toBeCloseTo(0.04 / 3);
  });

  it("bands sentiment and skips sessions without one", () => {
    const facts = unitFacts(
      [1, 2, 3, 4, 5, null].map((sentiment) => unit({}, { sentiment })),
    );
    expect(facts.sentiment).toEqual({
      avg: 3,
      rated: 5,
      negative: 2,
      neutral: 1,
      positive: 2,
    });
    expect(unitFacts([unit()]).sentiment).toBeNull();
  });

  it("gives no rates for an empty group", () => {
    const facts = unitFacts([]);
    expect(facts).toMatchObject({
      sessions: 0,
      error_share: null,
      cost: { total: 0, per_session: null },
    });
  });
});

describe("previous-run delta", () => {
  // The report's previous completed run: the same topics, but the first
  // ended badly a third of the time.
  const previousRun = {
    ...run,
    id: run.result.changes.previous_run_id,
    created_at: "2026-10-15T12:45:00Z",
    finished_at: "2026-10-15T12:47:09Z",
    result: {
      ...run.result,
      categories: run.result.categories.map((c) =>
        c.id === TOP
          ? {
              ...c,
              stats: {
                ...c.stats,
                outcomes: { resolved: 20, escalated: 6, unresolved: 4 },
              },
            }
          : c,
      ),
    },
  };
  const overview = topicsFromUnits("short", failures, run, units);
  const compared = compareOverview(overview, run, baselineFromRun(previousRun));

  it("gives each topic its previous value and the change", () => {
    const topics = byId(compared.topics);
    expect(topics[TOP].measure.value).toBeCloseTo(3 / 30);
    expect(topics[TOP].measure.previous).toBeCloseTo(10 / 30);
    expect(topics[TOP].measure.delta).toBeCloseTo(3 / 30 - 10 / 30);
    expect(topics[SUPPORT].measure).toMatchObject({ previous: 1, delta: 0 });
    // The share comparison is a different test; the measure has no q.
    expect(topics[TOP].measure.q).toBeNull();
    expect(topics[TOP].children[0].measure.delta).toBeCloseTo(0);
    expect(compared.totals.measure.previous).toBeCloseTo(29 / 73);
    expect(compared.totals.measure.delta).toBeCloseTo(0);
    expect(compared.compare).toEqual({
      kind: "previous_report",
      run_id: previousRun.id,
      as_of: previousRun.finished_at,
    });
  });

  it("carries the run's share change and its significance", () => {
    expect(byId(compared.topics)[POLICY].share_change).toEqual({
      previous: 0.23684210526315788,
      delta: -0.003965392934390771,
      q: 1,
      significant: false,
      is_new: false,
    });
  });

  it("leaves the share change out against a different run", () => {
    const other = compareOverview(
      overview,
      run,
      baselineFromRun({ ...previousRun, id: "another-run" }),
    );
    expect(byId(other.topics)[TOP].share_change).toBeNull();
    expect(byId(other.topics)[TOP].measure.previous).toBeCloseTo(10 / 30);
  });

  it("does not compare a filtered view with a whole report", () => {
    const sliced = topicsFromUnits("short", failures, run, units, {
      unitIds: sliceIds,
    });
    const result = compareOverview(sliced, run, baselineFromRun(previousRun));
    expect(result.compare).toBeNull();
    result.topics.forEach((topic) => {
      expect(topic.measure).toMatchObject({ previous: null, delta: null });
      expect(topic.share_change).toBeNull();
    });
  });

  it("compares a filtered view with the previous run under the same filter", () => {
    const before = units.map((u) =>
      u.sub_category_id === ERRORS_SUB
        ? { ...u, facets: { ...u.facets, outcome: "resolved" } }
        : u,
    );
    const options = { unitIds: sliceIds };
    const sliced = topicsFromUnits("short", failures, run, units, options);
    const baseline = baselineFromOverview(
      topicsFromUnits("short", failures, previousRun, before, options),
    );
    const result = compareOverview(sliced, run, baseline);
    const support = byId(result.topics)[SUPPORT];
    expect(support.measure).toMatchObject({ value: 1, previous: 0, delta: 1 });
    expect(support.children[0].measure.delta).toBe(1);
    expect(result.compare.run_id).toBe(previousRun.id);
  });
});
