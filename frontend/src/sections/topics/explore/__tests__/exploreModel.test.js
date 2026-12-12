import { describe, it, expect } from "vitest";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import { boundedReader } from "../../boundedReader";
import { unitsFromRun } from "./fixtures/unitsFromRun";
import { baselineFromRun } from "../compare";
import { topicsOverview } from "../topicsFromInsights";
import {
  exploreData,
  highlights,
  splitGroups,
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
      sessions: [10, 12, 90][i],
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
