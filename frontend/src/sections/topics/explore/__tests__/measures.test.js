import { describe, expect, it } from "vitest";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import {
  MEASURES,
  attributeMeasures,
  defaultMeasureId,
  isTested,
  measureFor,
  measureHeader,
  measuresFor,
} from "../measures";

const run = runFixture.result;

const facts = {
  sessions: 10,
  outcomes: { resolved: 5, partial: 1, escalated: 1, unresolved: 2 },
  error_share: 0.3,
  cost: { total: 0.5, per_session: 0.05 },
  latency: { p50: 1200, p95: 4100 },
  sentiment: { avg: 3.2, rated: 8, negative: 2, neutral: 3, positive: 3 },
  attributes: { asked_for_human: { type: "boolean", rate: 0.2, n: 10 } },
};

describe("lens defaults", () => {
  it("defaults to Ended badly on falls short", () => {
    expect(defaultMeasureId("short")).toBe("ended_badly");
    expect(measureFor("short")).toMatchObject({
      id: "ended_badly",
      label: "Ended badly",
      higher_is_better: false,
    });
  });

  it.each(["want", "feel"])("defaults to Resolution rate on %s", (lens) => {
    expect(defaultMeasureId(lens)).toBe("resolution_rate");
    expect(measureFor(lens).id).toBe("resolution_rate");
  });

  it("falls back to the lens default for an unknown or other-lens measure", () => {
    expect(measureFor("want", "nope").id).toBe("resolution_rate");
    // Felt negative is a How users feel measure only.
    expect(measureFor("short", "negative_share").id).toBe("ended_badly");
    expect(measureFor("feel", "negative_share").id).toBe("negative_share");
    expect(measureFor("custom", "nope").id).toBe("resolution_rate");
  });

  it("knows which changes were tested against chance", () => {
    // The server's test, where the reading says whether there was one.
    expect(isTested({ q: 0.4 }, "pct")).toBe(true);
    expect(isTested({ q: null }, "pct")).toBe(false);
    expect(isTested({ q: null }, "usd")).toBe(false);
    // Else by the unit: only a rate's is.
    expect(isTested({}, "pct")).toBe(true);
    for (const unit of ["usd", "ms", "score", "count", "number"])
      expect(isTested(null, unit)).toBe(false);
  });

  it("offers every built-in measure with its catalog fields", () => {
    MEASURES.forEach((m) => {
      expect(Object.keys(measureHeader(m))).toEqual([
        "id",
        "label",
        "unit",
        "higher_is_better",
      ]);
      expect(m.lenses.length).toBeGreaterThan(0);
    });
    expect(measuresFor("short").map((m) => m.id)).not.toContain(
      "negative_share",
    );
  });
});

describe("measure values", () => {
  it.each([
    ["resolution_rate", 0.5],
    ["ended_badly", 0.3],
    ["escalation_rate", 0.1],
    ["error_share", 0.3],
    ["cost_per_session", 0.05],
    ["latency_p50", 1200],
    ["latency_p95", 4100],
    ["sentiment", 3.2],
  ])("reads %s from a topic's facts", (id, expected) => {
    expect(measureFor("want", id).value(facts)).toBeCloseTo(expected);
  });

  it("reads Felt negative from the sessions with a sentiment", () => {
    expect(measureFor("feel", "negative_share").value(facts)).toBe(0.25);
  });

  it("gives null when the report records no outcome", () => {
    const bare = { ...facts, outcomes: null };
    ["resolution_rate", "ended_badly", "escalation_rate"].forEach((id) =>
      expect(measureFor("short", id).value(bare)).toBeNull(),
    );
  });
});

describe("attributeMeasures", () => {
  it("adds the report's yes/no and number attributes", () => {
    const [asked] = attributeMeasures(run);
    expect(measureHeader(asked)).toEqual({
      id: "attr:asked_for_human",
      label: "Asked for human",
      unit: "pct",
      higher_is_better: null,
    });
    expect(asked.value(facts)).toBe(0.2);
    expect(measureFor("short", "attr:asked_for_human", run).id).toBe(
      "attr:asked_for_human",
    );
  });

  it("leaves text attributes out", () => {
    const measures = attributeMeasures({
      settings: {
        attributes: [
          { key: "plan", type: "string" },
          { key: "items", type: "number" },
        ],
      },
    });
    expect(measures.map((m) => [m.id, m.unit])).toEqual([
      ["attr:items", "number"],
    ]);
    expect(measures[0].value({ attributes: { items: { mean: 2.5 } } })).toBe(
      2.5,
    );
  });
});
