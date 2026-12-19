import { describe, expect, it } from "vitest";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import { formatDay } from "src/sections/projects/Insights/insightsFormat";
import {
  TOPIC_LENSES,
  asOfDay,
  categoryResolution,
  finishedRun,
  lensTopicCount,
  pickSources,
  sampleOf,
  sampleText,
  topicsOverview,
} from "../topicsFromInsights";

const configs = configsFixture.result.configs;
const run = runFixture.result;
const failures = configs.find((c) => c.id === run.config_id);

const runAt = (id, status, finished = null) => ({
  id,
  status,
  created_at: finished ?? "2026-10-20T00:00:00Z",
  finished_at: finished,
});
const report = (id, unit, lens, latest_run, runs) => ({
  id,
  unit,
  lens,
  latest_run,
  runs,
});

describe("categoryResolution", () => {
  it("is the category's resolved share of its sessions", () => {
    const category = run.result.categories.find((c) => c.id === "a55e9078defc");
    // 16 of 30 resolved.
    expect(categoryResolution(category)).toBeCloseTo(16 / 30);
  });

  it("is null without outcomes or sessions", () => {
    expect(categoryResolution({ stats: { count: 5 } })).toBeNull();
    expect(
      categoryResolution({ stats: { count: 0, outcomes: { resolved: 0 } } }),
    ).toBeNull();
    expect(categoryResolution(undefined)).toBeNull();
  });
});

describe("pickSources", () => {
  it("maps session reports to their Topics lens", () => {
    const sources = pickSources(configs);
    expect(sources.short).toEqual({
      config: failures,
      run: failures.latest_run,
    });
    expect(sources.want).toBeNull();
    expect(sources.feel).toBeNull();
  });

  it("skips traces and users reports and personas or custom lenses", () => {
    const done = runAt("r1", "completed", "2026-10-15T00:00:00Z");
    const sources = pickSources([
      report("c1", "traces", "usage", done),
      report("c2", "users", "experience", done),
      report("c3", "sessions", "personas", done),
      report("c4", "sessions", "custom", done),
    ]);
    expect(sources).toEqual({ want: null, short: null, feel: null });
  });

  it("takes the report whose newest finished run is newest", () => {
    const n1 = runAt("n1", "completed", "2026-10-12T00:00:00Z");
    const { want } = pickSources([
      report(
        "old",
        "sessions",
        "usage",
        runAt("o1", "completed", "2026-10-10"),
      ),
      // Its latest run failed; its run list holds a newer finished one.
      report("new", "sessions", "usage", runAt("n2", "failed"), [
        runAt("n2", "failed"),
        n1,
      ]),
      report("busy", "sessions", "usage", runAt("b1", "running")),
    ]);
    expect(want.config.id).toBe("new");
    expect(want.run).toBe(n1);
  });

  it("keeps a report with no finished run, so the page can say why", () => {
    const failed = report("f", "sessions", "experience", runAt("f1", "failed"));
    expect(finishedRun(failed)).toBeNull();
    expect(pickSources([failed]).feel).toEqual({ config: failed, run: null });
  });
});

describe("topicsOverview", () => {
  const overview = topicsOverview("short", failures, run);

  it("gives the live overview's shape, labelled as a sample", () => {
    expect(overview).toMatchObject({
      lens: "short",
      source: "insights_report",
      sample: { n: 108, report_id: failures.id, run_id: run.id },
      totals: { sessions: 73 },
    });
    // formatDay reads local time; at UTC+6 or later 18:18Z is Oct 16.
    const day = formatDay(run.finished_at);
    expect(sampleText(overview.sample, new Date("2026-12-01T12:00:00Z"))).toBe(
      `From report · sample of 108 · as of ${day}`,
    );
    expect(overview).toMatchObject({
      taxonomy_version: null,
      measure: { id: "resolution_rate", higher_is_better: true },
    });
  });

  it("adds the year to a sample from an earlier year", () => {
    expect(asOfDay(run.finished_at, new Date("2027-06-01T12:00:00Z"))).toBe(
      `${formatDay(run.finished_at)}, 2026`,
    );
  });

  it("falls back to the analysed count when the run has no sample size", () => {
    const noSize = { ...run, sample_size: undefined };
    expect(sampleOf(failures, noSize).n).toBe(73);
  });

  it("marks topics new since the previous run and keeps the tree fields", () => {
    const fresh = topicsOverview("short", failures, {
      ...run,
      result: {
        ...run.result,
        changes: {
          categories: [{ category_id: "3ffe0720fc9b", is_new: true }],
        },
      },
    });
    const byId = Object.fromEntries(fresh.topics.map((t) => [t.id, t]));
    expect(byId["3ffe0720fc9b"].chips).toEqual(["new"]);
    expect(byId.a55e9078defc).toMatchObject({
      chips: [],
      parent_id: null,
      status: "active",
      has_children: true,
      measure: { previous: null, delta: null },
    });
  });

  it("lists top-level categories as topics, largest first", () => {
    expect(overview.topics.map((t) => [t.id, t.sessions])).toEqual([
      ["a55e9078defc", 30],
      ["3ffe0720fc9b", 26],
      ["ea1800426229", 17],
    ]);
    const [first, second] = overview.topics;
    expect(first.outcomes).toEqual({
      resolved: 16,
      partial: 7,
      escalated: 2,
      unresolved: 1,
    });
    expect(first.measure.value).toBeCloseTo(16 / 30);
    expect(first.sparkline[0]).toEqual({ date: "2026-10-09", value: 5 });
    // Abandoned counts as unresolved.
    expect(second.outcomes.unresolved).toBe(26);
  });

  it("leaves outcomes empty when the lens records none", () => {
    const { topics, other } = topicsOverview("want", failures, {
      ...run,
      result: {
        totals: { count: 4 },
        categories: [
          { id: "x", name: "X", level: 1, stats: { count: 4, share: 1 } },
          { id: "o", name: "Other", level: 1, stats: { count: 2 } },
        ],
      },
    });
    expect(topics.map((t) => [t.id, t.outcomes, t.measure.value])).toEqual([
      ["x", null, null],
    ]);
    expect(other.sessions).toBe(2);
  });
});

describe("lensTopicCount", () => {
  it("counts the topics of a lens's newest finished report", () => {
    const sources = pickSources(configs);
    expect(lensTopicCount(sources.short)).toBe(3);
    // The full run has no distribution; its categories count the same.
    expect(lensTopicCount({ config: failures, run })).toBe(
      topicsOverview("short", failures, run).topics.length,
    );
  });

  it("leaves Other and unmatched out, as the overview does", () => {
    const distribution = [
      { category_id: "a", name: "Billing", count: 4, status: "active" },
      { category_id: "o", name: "Other", count: 2, status: "active" },
      { category_id: "u", name: "Unsorted", count: 1, status: "unmatched" },
    ];
    expect(lensTopicCount({ config: failures, run: { distribution } })).toBe(1);
  });

  it("has no count without a finished report", () => {
    expect(lensTopicCount(null)).toBeNull();
    expect(lensTopicCount({ config: failures, run: null })).toBeNull();
    expect(lensTopicCount({ config: failures, run: { id: "r" } })).toBeNull();
  });
});

describe("TOPIC_LENSES", () => {
  it("gives every lens a one-line description", () => {
    TOPIC_LENSES.forEach((lens) => {
      expect(lens.description).toMatch(/^Groups sessions by /);
      expect(lens.description.split(" ").length).toBeLessThanOrEqual(10);
    });
  });
});
