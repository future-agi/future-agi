import { describe, expect, it, vi } from "vitest";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: { project: {} },
}));

import {
  FIXED_PRESET,
  LEGACY_DAY,
  SAMPLE_SIZES,
  askSeed,
  buildRerunPayload,
  buildRunPayload,
  countedScope,
  describeFilter,
  editableScope,
  fixedScope,
  isFixedScope,
  lastScope,
  reanchorScope,
  sameTopicsDays,
  sampleSentence,
  sampleShareTip,
  sampleSizeOptions,
  savedDateOption,
  scopeDateLabel,
  scopeHeadline,
  scopeRest,
  seedTopic,
  shownScopeLabel,
  spreadPick,
  storedScope,
  toPopulation,
} from "../insightsScope";
import {
  defaultScope,
  presetWindow,
  windowItem,
  withFilters,
} from "src/sections/projects/observeScope";

const STATUS = {
  column_id: "status",
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value: "ERROR",
  },
};
const NOW = new Date("2026-10-15T12:00:00Z");
const RANGE = ["2026-10-01T00:00:00.000Z", "2026-10-02T00:00:00.000Z"];

describe("scopes", () => {
  it("stores a preset scope with its window as a created_at filter", () => {
    const scope = withFilters(defaultScope("sessions", NOW), [STATUS]);
    const window = presetWindow("7D", NOW);
    expect(storedScope(scope)).toEqual({
      filters: [STATUS, windowItem(window)],
      label: "Past 7D · 1 filter",
      preset: "7D",
      window,
    });
    expect(countedScope({ ...scope, search: "ada" })).toEqual({
      filters: [STATUS, windowItem(window)],
      search: "ada",
    });
  });

  it("reads a saved scope back for the bar, its preset moved to now", () => {
    const later = new Date("2026-10-20T08:00:00Z");
    const saved = storedScope(
      withFilters(defaultScope("sessions", NOW), [STATUS]),
    );
    expect(editableScope(saved, "sessions", later)).toEqual({
      unit: "sessions",
      filters: [STATUS],
      dateOption: "7D",
      window: presetWindow("7D", later),
      label: "Past 7D · 1 filter",
    });
    const custom = editableScope(
      { filters: [windowItem(RANGE)], preset: "Custom" },
      "traces",
      later,
    );
    expect(custom).toMatchObject({ dateOption: "Custom", window: RANGE });
    expect(reanchorScope(custom, later)).toBe(custom);
  });

  it("maps the presets of reports saved before Observe's", () => {
    expect(savedDateOption({ preset: "7d" })).toBe("7D");
    expect(savedDateOption({ preset: "30d" })).toBe("30D");
    expect(savedDateOption({ preset: "24h" })).toBe(LEGACY_DAY);
    // A window without a preset is a custom range; no window reads all time.
    expect(savedDateOption({ filters: [windowItem(RANGE)] })).toBe("Custom");
    expect(savedDateOption({ label: "All" })).toBeNull();

    const week = editableScope(
      { preset: "7d", filters: [STATUS, windowItem(RANGE)] },
      "traces",
      NOW,
    );
    expect(week).toMatchObject({
      dateOption: "7D",
      window: presetWindow("7D", NOW),
      label: "Past 7D · 1 filter",
    });
    // "24h" has no Observe match: still the 24 hours ending now.
    const day = editableScope({ preset: "24h" }, "traces", NOW);
    expect(day.window).toEqual([
      "2026-10-14T12:00:00.000Z",
      "2026-10-15T12:00:00.000Z",
    ]);
    expect(scopeDateLabel(day)).toBe("Past 24h");
    const all = editableScope({ label: "All" }, "traces", NOW);
    expect(all.label).toBe("All time");
    expect(scopeDateLabel(all)).toBe("All time");
  });

  it("hands the Ask page a report's scope, never a legacy preset", () => {
    const later = new Date("2026-10-20T08:00:00Z");
    const saved = {
      ...storedScope(withFilters(defaultScope("users", NOW), [STATUS])),
      search: "acme",
    };
    expect(askSeed(saved, "users", later)).toEqual({
      unit: "users",
      filters: [STATUS, windowItem(presetWindow("7D", later))],
      dateOption: "7D",
      window: presetWindow("7D", later),
      search: "acme",
      label: "Past 7D · 1 filter · “acme”",
    });
    // Instant eval keeps Observe presets only: a rolling day is a range.
    expect(askSeed({ preset: "24h" }, "traces", NOW)).toMatchObject({
      dateOption: "Custom",
      window: ["2026-10-14T12:00:00.000Z", "2026-10-15T12:00:00.000Z"],
      label: "Custom range",
    });
    expect(askSeed(fixedScope("12 sessions"), "sessions", NOW)).toBeNull();
    expect(askSeed({ label: "All" }, "sessions", NOW)).toBeNull();
  });

  it("keeps a handed-over set fixed", () => {
    const fixed = fixedScope("46 sessions from Instant eval");
    expect(isFixedScope(fixed)).toBe(true);
    expect(fixed.preset).toBe(FIXED_PRESET);
    expect(lastScope({ scope: {}, latest_run: { scope: fixed } })).toEqual(
      fixed,
    );
  });

  // Rows from a report's category keep the window it read them
  // in, so the new report reads each user's activity there only.
  it("keeps the source report's window with rows handed over from it", () => {
    expect(
      fixedScope("Churned · Weekly", [
        "2026-10-01T00:00:00+00:00",
        "2026-10-08T00:00:00+00:00",
      ]),
    ).toEqual({
      label: "Churned · Weekly",
      preset: FIXED_PRESET,
      window: ["2026-10-01T00:00:00.000Z", "2026-10-08T00:00:00.000Z"],
    });
    expect(fixedScope("12 sessions")).toEqual({
      label: "12 sessions",
      preset: FIXED_PRESET,
    });
    expect(
      fixedScope("12 sessions", ["not a date", "2026-10-08T00:00:00Z"]),
    ).not.toHaveProperty("window");
    expect(
      fixedScope("12 sessions", ["2026-10-01T00:00:00Z"]),
    ).not.toHaveProperty("window");
  });

  it("describes filters in words", () => {
    expect(describeFilter(STATUS)).toBe("Status is ERROR");
    expect(
      describeFilter({
        display_name: "Did the agent resolve it?",
        filter_config: { col_type: "EVAL_METRIC", filter_value: ["No"] },
      }),
    ).toBe("No · Did the agent resolve it?");
  });
});

describe("payloads", () => {
  const draft = {
    name: "  Failures  ",
    unit: "sessions",
    lens: "failures",
    question: "Where is the agent failing?",
    agentDescription: "Harbor",
    instructions: "",
    sampleSize: 5000,
    attributes: [
      {
        key: "asked_for_human",
        type: "boolean",
        description: "d",
        filter_by: true,
      },
      { key: "score", type: "number", description: "", filter_by: true },
      { key: "", type: "boolean" },
    ],
  };

  it("cleans a population: unique, non-empty ids, optional fields", () => {
    expect(
      toPopulation([
        { id: "a", time: "2026-10-15T00:00:00Z", user_id: "u1" },
        { id: "a", time: "dup" },
        { id: "", time: "x" },
        { id: 42, user_id: null },
      ]),
    ).toEqual([
      { id: "a", time: "2026-10-15T00:00:00Z", user_id: "u1" },
      { id: "42" },
    ]);
  });

  it("builds a new-report request the server reads the rows of", () => {
    const scope = storedScope(defaultScope("sessions", NOW));
    const body = buildRunPayload({ projectId: "p1", draft, scope });
    expect(body).not.toHaveProperty("population");
    expect(
      buildRunPayload({
        projectId: "p1",
        draft,
        scope,
        population: [{ id: "s1" }, { id: "s2" }],
      }),
    ).toEqual({
      project_id: "p1",
      config: {
        name: "Failures",
        unit: "sessions",
        lens: "failures",
        question: "Where is the agent failing?",
        agent_description: "Harbor",
        instructions: "",
        attributes: [
          {
            key: "asked_for_human",
            type: "boolean",
            description: "d",
            filter_by: true,
          },
          { key: "score", type: "number", description: "", filter_by: false },
        ],
        sample_size: 1000,
      },
      scope,
      population: [{ id: "s1" }, { id: "s2" }],
      sample_size: 1000,
    });
  });

  it("builds a rerun request for a saved report", () => {
    expect(
      buildRerunPayload({
        projectId: "p1",
        configId: "c1",
        scope: { label: "All" },
        population: [{ id: "t1", user_id: "u" }],
        sampleSize: 4,
      }),
    ).toEqual({
      project_id: "p1",
      config_id: "c1",
      scope: { label: "All" },
      population: [{ id: "t1", user_id: "u" }],
      sample_size: 10,
    });
  });

  it("asks to rediscover categories with the run, not before it", () => {
    // A refused run (credits, rate limit) then keeps the saved categories.
    expect(
      buildRerunPayload({
        projectId: "p1",
        configId: "c1",
        scope: { label: "All" },
        resetTaxonomy: true,
      }),
    ).toEqual({
      project_id: "p1",
      config_id: "c1",
      scope: { label: "All" },
      reset_taxonomy: true,
    });
    expect(
      buildRerunPayload({ projectId: "p1", configId: "c1", scope: {} }),
    ).not.toHaveProperty("reset_taxonomy");
  });
});

describe("sampleSentence", () => {
  it("says when everything is read", () => {
    expect(
      sampleSentence({ unit: "sessions", total: 108, sampleSize: 300 }),
    ).toBe("Analysing all 108 sessions");
  });

  it("says how large the sample is and how it is drawn", () => {
    // A scope's sample is the server's uniform random draw.
    expect(
      sampleSentence({ unit: "traces", total: 12345, sampleSize: 300 }),
    ).toBe("Analysing a random sample of 300 of 12,345 traces");
    expect(
      sampleSentence({
        unit: "users",
        total: 1000,
        isLowerBound: true,
        sampleSize: 300,
      }),
    ).toBe("Analysing a random sample of 300 of 1,000+ users");
    // Rows handed over are sampled evenly across them.
    expect(
      sampleSentence({
        unit: "traces",
        total: 1200,
        sampleSize: 300,
        handedOver: true,
      }),
    ).toBe("Analysing an even sample of 300 of 1,200 traces");
  });

  // A map selection hands over one session per dot: every one handed over
  // is read, but that is not all of the selection.
  it("never calls a sample of a larger selection all", () => {
    const seed = { unit: "sessions", total: 142, sampleSize: 300 };
    const handed = { ...seed, handedOver: true, ofTotal: 12551 };
    expect(sampleSentence(handed)).toBe("Analysing 142 of 12,551 sessions");
    expect(sampleShareTip(handed)).toBe(
      "Reads every one handed over, a sample of the selection",
    );
    expect(sampleSentence({ ...seed, handedOver: true, ofTotal: 142 })).toBe(
      "Analysing all 142 sessions",
    );
  });
});

describe("sampleShareTip", () => {
  it("gives the share of the scope a random sample reads", () => {
    expect(sampleShareTip({ total: 15000, sampleSize: 300 })).toBe(
      "Reads 2% of them, picked at random",
    );
    expect(sampleShareTip({ total: 184230, sampleSize: 300 })).toBe(
      "Reads under 1% of them, picked at random",
    );
    // Short of everything never rounds up to 100%.
    expect(sampleShareTip({ total: 1001, sampleSize: 1000 })).toBe(
      "Reads 99% of them, picked at random",
    );
  });

  it("says when every row is read", () => {
    expect(sampleShareTip({ total: 108, sampleSize: 300 })).toBe(
      "Reads every one",
    );
  });

  it("says a handed-over set is sampled evenly", () => {
    expect(
      sampleShareTip({ total: 1200, sampleSize: 300, handedOver: true }),
    ).toBe("Reads 25% of them, spread evenly");
  });

  it("bounds the share while users are still being counted", () => {
    expect(
      sampleShareTip({ total: 1000, isLowerBound: true, sampleSize: 300 }),
    ).toBe("Reads at most 30% of them, picked at random");
    // 500 of 1,080 is 46.3%: a bound never rounds below the share.
    expect(
      sampleShareTip({ total: 1080, isLowerBound: true, sampleSize: 500 }),
    ).toBe("Reads at most 47% of them, picked at random");
    expect(
      sampleShareTip({ total: 1005, isLowerBound: true, sampleSize: 1000 }),
    ).toBe("Reads under 100% of them, picked at random");
    expect(
      sampleShareTip({ total: 200, isLowerBound: true, sampleSize: 300 }),
    ).toBe("");
  });

  it("says nothing before there is a count", () => {
    expect(sampleShareTip({ total: undefined, sampleSize: 300 })).toBe("");
    expect(sampleShareTip({ total: 0, sampleSize: 300 })).toBe("");
  });
});

describe("scopeHeadline", () => {
  it("puts the count before the scope", () => {
    expect(
      scopeHeadline({
        unit: "sessions",
        total: 184230,
        scopeText: "Past 7D · 1 filter",
      }),
    ).toEqual({ count: "184,230 sessions", detail: " · Past 7D · 1 filter" });
    expect(
      scopeHeadline({ unit: "users", total: 1000, isLowerBound: true }),
    ).toEqual({ count: "1,000+ users", detail: "" });
    expect(scopeHeadline({ unit: "traces", total: 1 }).count).toBe("1 trace");
  });

  it("reads rows from a topic as in that topic, others by their source", () => {
    expect(
      scopeHeadline({
        unit: "sessions",
        total: 12,
        topic: "Refunds",
        source: "Topics: Refunds",
        scopeText: "Refunds",
      }),
    ).toEqual({ count: "12 sessions", detail: " in topic Refunds" });
    // Part of a topic says which part, after the topic's name.
    expect(
      scopeHeadline({
        unit: "sessions",
        total: 1000,
        topic: "Refunds",
        source: "Topics: Refunds",
        scopeText: "Refunds · newest of 12,480",
      }).detail,
    ).toBe(" in topic Refunds · newest of 12,480");
    expect(
      scopeHeadline({
        unit: "sessions",
        total: 12,
        source: "Instant eval: Was it resolved?",
        scopeText: "No",
      }).detail,
    ).toBe(" from Instant eval: Was it resolved? · No");
  });

  it("keeps a handed-over label, naming the source once", () => {
    expect(
      scopeHeadline({
        unit: "sessions",
        total: 12,
        source: "Weekly review",
        scopeText: "Billing · Weekly review",
      }).detail,
    ).toBe(" from Weekly review · Billing");
    expect(
      scopeHeadline({
        unit: "sessions",
        total: 12,
        source: "Weekly review",
        scopeText: "Weekly review",
      }).detail,
    ).toBe(" from Weekly review");
    expect(
      scopeHeadline({
        unit: "sessions",
        total: 12,
        source: "Instant eval: Was it resolved?",
        scopeText: "Was it resolved?",
      }).detail,
    ).toBe(" from Instant eval: Was it resolved?");
  });

  it("gives what a handed-over label adds to its source", () => {
    expect(scopeRest("Refund status · Weekly review", "Weekly review")).toBe(
      "Refund status",
    );
    expect(scopeRest("Weekly review", "Weekly review")).toBe("");
    expect(scopeRest("Refunds", "Topics: Refunds")).toBe("");
    expect(scopeRest("Past 7D · 1 filter", undefined)).toBe(
      "Past 7D · 1 filter",
    );
    expect(scopeRest(undefined, "Weekly review")).toBe("");
  });

  it("names an Ask hand-off's question once", () => {
    const asked = "Did it resolve the issue?";
    const source = `Instant eval: ${asked}`;
    expect(scopeRest(`No · ${asked}`, source)).toBe("No");
    expect(scopeRest(`No · ${asked} · 300 of 1,241`, source)).toBe(
      "No · 300 of 1,241",
    );
    const line = scopeHeadline({
      unit: "sessions",
      total: 241,
      source,
      scopeText: `No · ${asked}`,
    });
    expect(line.detail).toBe(` from ${source} · No`);
  });

  it("has nothing to say before the count", () => {
    expect(scopeHeadline({ unit: "sessions", total: undefined })).toBeNull();
  });
});

describe("seedTopic", () => {
  it("names the topic a seed came from", () => {
    expect(seedTopic({ source: "Topics: Refunds" })).toBe("Refunds");
    expect(seedTopic({ source: "Instant eval: Was it resolved?" })).toBe("");
    expect(seedTopic(undefined)).toBe("");
  });
});

describe("spreadPick", () => {
  const items = Array.from({ length: 100 }, (_, i) => i);

  it("spreads picks over the list", () => {
    expect(spreadPick(items, 3)).toEqual([0, 33, 66]);
  });

  it("moves to other distinct picks on each offset", () => {
    const next = spreadPick(items, 3, 1);
    expect(next).toEqual([16, 49, 82]);
    expect(new Set(spreadPick(items, 3, 7)).size).toBe(3);
  });

  it("returns everything when there are few items", () => {
    expect(spreadPick([1, 2], 3)).toEqual([1, 2]);
  });
});

describe("sameTopicsDays", () => {
  const NOW = Date.parse("2026-12-25T12:00:00Z");
  const run = (scope, started_at = "2026-12-25T09:00:00Z") => ({
    started_at,
    scope,
  });
  const dates = {
    column_id: "created_at",
    filter_config: {
      filter_type: "datetime",
      filter_op: "between",
      filter_value: ["2026-12-18T00:00:00Z", "2026-12-26T00:00:00Z"],
    },
  };
  const country = {
    column_id: "country",
    filter_config: { filter_type: "text", filter_op: "equals" },
  };

  it("is the period Topics shows for the days a run read", () => {
    expect(sameTopicsDays(run({ preset: "7D", filters: [dates] }), NOW)).toBe(
      7,
    );
    expect(sameTopicsDays(run({ preset: "30D" }), NOW)).toBe(30);
    expect(sameTopicsDays(run({ preset: "3M" }), NOW)).toBe(90);
  });

  it("is none for a period Topics does not offer, or a part of the data", () => {
    expect(sameTopicsDays(run({ preset: "12M" }), NOW)).toBeNull();
    expect(sameTopicsDays(run({ preset: "Custom" }), NOW)).toBeNull();
    expect(sameTopicsDays(run({}), NOW)).toBeNull();
    expect(sameTopicsDays(null, NOW)).toBeNull();
    expect(
      sameTopicsDays(run({ preset: "7D", filters: [dates, country] }), NOW),
    ).toBeNull();
    expect(
      sameTopicsDays(run({ preset: "7D", search: "acme" }), NOW),
    ).toBeNull();
  });

  it("is none once a seventh of the days has passed", () => {
    const yesterday = "2026-12-24T11:00:00Z";
    expect(sameTopicsDays(run({ preset: "7D" }, yesterday), NOW)).toBeNull();
    expect(sameTopicsDays(run({ preset: "30D" }, yesterday), NOW)).toBe(30);
    expect(sameTopicsDays(run({ preset: "7D" }, ""), NOW)).toBeNull();
  });
});

describe("shownScopeLabel", () => {
  // Local days of this year, so the label carries no year.
  const year = new Date().getFullYear();
  const day = (d, ...time) => new Date(year, 9, d, ...time).toISOString();

  it("names the days a custom range read, keeping the filters", () => {
    expect(
      shownScopeLabel({
        label: "Custom range · 1 filter",
        preset: "Custom",
        window: [day(22), day(23, 23, 59, 59, 999)],
      }),
    ).toBe("Oct 22–23 · 1 filter");
    expect(
      shownScopeLabel({
        label: "Custom range",
        preset: "Custom",
        window: [day(22), day(22, 23, 59, 59, 999)],
      }),
    ).toBe("Oct 22");
  });

  it("names a window ending at midnight by the last day it read", () => {
    expect(
      shownScopeLabel({
        label: "Custom range",
        preset: "Custom",
        window: [day(22), day(23)],
      }),
    ).toBe("Oct 22");
  });

  it("keeps any other scope as stored", () => {
    const window = [day(15), day(22)];
    expect(shownScopeLabel({ label: "Past 7D", preset: "7D", window })).toBe(
      "Past 7D",
    );
    expect(shownScopeLabel({ label: "Custom range", preset: "Custom" })).toBe(
      "Custom range",
    );
    expect(
      shownScopeLabel({
        label: "12 sessions from Instant eval",
        preset: "fixed",
      }),
    ).toBe("12 sessions from Instant eval");
    expect(shownScopeLabel({ label: "All" })).toBe("All");
    expect(shownScopeLabel(undefined)).toBe("");
  });

  it("describes a scope saved with no label from its days and filters", () => {
    // A report the server wrote (no scope bar label) read one week.
    expect(
      shownScopeLabel({
        preset: "Custom",
        filters: [],
        window: [day(13), day(19, 23, 59, 59, 999)],
      }),
    ).toBe("Oct 13–19");
    expect(
      shownScopeLabel({
        preset: "Custom",
        filters: [STATUS],
        window: [day(13), day(19, 23, 59, 59, 999)],
      }),
    ).toBe("Oct 13–19 · 1 filter");
    expect(shownScopeLabel({ preset: "7D", filters: [] })).toBe("Past 7D");
    // All of the data: nothing to name, the caller says "All".
    expect(shownScopeLabel({})).toBe("");
    expect(shownScopeLabel({ filters: [] })).toBe("");
  });

  it("includes a custom saved sample size in sampleSizeOptions in sorted order", () => {
    expect(sampleSizeOptions(200)).toEqual([50, 100, 200, 300, 500, 1000]);
    expect(sampleSizeOptions(300)).toEqual(SAMPLE_SIZES);
    expect(sampleSizeOptions(null)).toEqual(SAMPLE_SIZES);
    expect(sampleSizeOptions(undefined)).toEqual(SAMPLE_SIZES);
  });
});
