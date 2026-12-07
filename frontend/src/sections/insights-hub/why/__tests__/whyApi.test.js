import { describe, expect, it, vi } from "vitest";

vi.mock("react-apexcharts", () => ({ default: () => null }));

import { isContractedApiPath } from "src/api/contracts/api-surface";
import {
  LANES,
  POLL_MS,
  changeIsWorse,
  chipName,
  confidenceLine,
  countWords,
  formatValue,
  groupSources,
  isFinalError,
  leadEventId,
  metricLabel,
  oddsTiles,
  pollInterval,
  questionOf,
  shouldRetry,
  shownChecks,
  shownConfidence,
  snapshotNotes,
  stripSources,
} from "../whyApi";
import {
  COMPARE_AFTER_MS,
  forkChartModel,
  rolloutOf,
  tooltipWhen,
} from "../ForkChart";
import { ALL_STATES_SOURCES, PROMPT_EVENT, explanation } from "./whyFixtures";

describe("the API contract", () => {
  // The page reads through apiPath(), which refuses a path the generated
  // contract does not list. This fails until the backend change that adds
  // the read has regenerated the contract on this branch's base.
  it("lists the explanation read the page makes", () => {
    expect(
      isContractedApiPath("/tracer/why/explanations/{explanation_id}/"),
    ).toBe(true);
  });
});

describe("chipName", () => {
  it.each([
    ["kb", "not_connected", "KB (Knowledge base), Not connected"],
    ["traffic", "no_change", "Traffic (Kinds of requests), No change"],
    ["prompt", "cause", "Prompts, Cause"],
    ["gateway", "not_tested", "Gateway, Not checked"],
  ])("names %s in state %s %j", (lane, state, name) => {
    expect(chipName(lane, state)).toBe(name);
  });
});

describe("isFinalError", () => {
  it.each([400, 401, 402, 403, 404])("treats %s as final", (status) => {
    expect(isFinalError(status)).toBe(true);
  });

  it.each([500, 502, undefined])("lets %s be retried", (status) => {
    expect(isFinalError(status)).toBe(false);
  });
});

describe("the read's polling and retries", () => {
  const query = (status, runStatus) => ({
    state: { status, data: runStatus ? { status: runStatus } : undefined },
  });

  it.each(["pending", "running"])("polls a %s run", (runStatus) => {
    expect(pollInterval(query("success", runStatus))).toBe(POLL_MS);
  });

  it.each(["completed", "failed", undefined])(
    "stops polling a run that is %s",
    (runStatus) => {
      expect(pollInterval(query("success", runStatus))).toBe(false);
    },
  );

  it("stops polling once the read has failed, even mid-run", () => {
    expect(pollInterval(query("error", "running"))).toBe(false);
    expect(pollInterval(undefined)).toBe(false);
  });

  it.each([400, 401, 402, 403, 404])("does not retry a %s", (statusCode) => {
    expect(shouldRetry(0, { statusCode })).toBe(false);
    expect(shouldRetry(0, { response: { status: statusCode } })).toBe(false);
  });

  it("retries a server fault or no answer twice", () => {
    expect(shouldRetry(0, { statusCode: 500 })).toBe(true);
    expect(shouldRetry(1, new Error("network"))).toBe(true);
    expect(shouldRetry(2, { statusCode: 500 })).toBe(false);
  });
});

describe("stripSources", () => {
  it.each([
    ["no snapshot", null],
    ["no sources", {}],
    ["sources that are not a list", { sources: "prompt" }],
  ])("reads every lane as not connected with %s", (_label, result) => {
    const sources = stripSources(result);
    expect(sources.map((s) => s.lane)).toEqual(LANES);
    expect(new Set(sources.map((s) => s.state))).toEqual(
      new Set(["not_connected"]),
    );
  });

  it("orders by state, then by lane", () => {
    const sources = stripSources({ sources: ALL_STATES_SOURCES });
    expect(sources.map((s) => `${s.state}:${s.lane}`)).toEqual([
      "cause:model",
      "partly:prompt",
      "not_it:tool",
      "after:eval",
      "not_tested:kb",
      "no_change:gateway",
      "no_change:traffic",
      "not_connected:agent",
    ]);
    expect(
      groupSources(sources).map((g) => [g.label, g.sources.length]),
    ).toEqual([
      ["Cause", 1],
      ["Part cause", 1],
      ["Not it", 1],
      ["Came after", 1],
      ["Not checked", 1],
      [null, 2],
      ["Connect", 1],
    ]);
  });

  it("never reads an unconnected lane as no change", () => {
    const sources = stripSources({
      sources: [{ source: "kb", state: "no_change", word: "No change" }],
      lanes: [{ source: "kb", state: "not_connected", origin: "" }],
    });
    expect(sources.find((s) => s.lane === "kb").state).toBe("not_connected");
  });

  it("keeps the first row of a lane named twice and ignores unknown lanes", () => {
    const sources = stripSources({
      sources: [
        { source: "prompt", state: "cause", word: "first" },
        { source: "prompt", state: "not_it", word: "second" },
        { source: "release", state: "cause", word: "old lane name" },
        null,
      ],
    });
    expect(sources).toHaveLength(8);
    expect(sources[0]).toMatchObject({ lane: "prompt", word: "first" });
  });
});

describe("shownConfidence", () => {
  const connected = stripSources({
    sources: LANES.map((source) => ({ source, state: "no_change" })),
  });

  it.each([
    ["very_likely", connected, "very_likely"],
    ["very_likely", undefined, "likely"],
    ["likely", connected, "likely"],
    ["timing_only", undefined, "timing_only"],
    ["cant_separate", undefined, "cant_separate"],
    [null, connected, null],
    ["sure", connected, null],
  ])("shows %s as %s (with these lanes)", (confidence, sources, shown) => {
    const result = { confidence, sources: sources ? undefined : [] };
    expect(shownConfidence(result, sources ?? stripSources(result))).toBe(
      shown,
    );
  });

  it("holds the cap the server names, even with every lane in the strip", () => {
    expect(
      shownConfidence(
        { confidence: "very_likely", confidence_capped_by: ["kb"] },
        connected,
      ),
    ).toBe("likely");
  });
});

describe("confidenceLine", () => {
  const connected = stripSources({
    sources: LANES.map((source) => ({ source, state: "no_change" })),
  });

  it("says why a verdict is held at Likely", () => {
    const { result } = explanation();
    expect(confidenceLine(result)).toBe("Likely · 6 sources not connected");
  });

  it("counts a lane the server names but the strip shows read as not read", () => {
    const result = { confidence: "likely", confidence_capped_by: ["kb"] };
    expect(confidenceLine(result, connected)).toBe(
      "Likely · 1 source not read",
    );
    const both = stripSources({
      sources: LANES.map((source) => ({
        source,
        state: source === "agent" ? "not_connected" : "no_change",
      })),
    });
    expect(
      confidenceLine(
        { confidence: "likely", confidence_capped_by: ["agent", "kb"] },
        both,
      ),
    ).toBe("Likely · 2 sources: 1 not connected, 1 not read");
  });

  it.each([
    ["very_likely", "Very likely"],
    ["likely", "Likely"],
    ["timing_only", "Only timing so far"],
    ["cant_separate", "Can't separate yet"],
    [null, null],
  ])("is just the word for %s with every lane checked", (confidence, line) => {
    expect(confidenceLine({ confidence }, connected)).toBe(line);
  });
});

describe("shownChecks", () => {
  it("leaves out the checks that did not run", () => {
    const { result } = explanation();
    expect(shownChecks(result).map((check) => check.id)).toEqual([
      "timing",
      "same_days",
    ]);
    expect(
      shownChecks({
        checks: [
          { id: "a", label: "A", state: "not_applicable", text: "x" },
          { id: "b", label: "B", state: "fail", text: "y" },
          null,
          { id: "c", state: "pass" },
        ],
      }).map((check) => check.id),
    ).toEqual(["b"]);
    expect(shownChecks({ checks: "timing" })).toEqual([]);
  });
});

describe("snapshotNotes", () => {
  it("says when the numbers are from and when the change recovered", () => {
    expect(
      snapshotNotes(
        explanation({
          truth_status: "recovered",
          recovered_at: "2026-12-03T05:00:00+00:00",
        }),
      ).map((note) => note.text),
    ).toEqual(["Numbers as of Dec 2, 00:00 UTC", "Recovered on Dec 3"]);
  });

  it("says nothing it does not know", () => {
    expect(snapshotNotes(explanation()).map((note) => note.key)).toEqual([
      "snapshot",
    ]);
    expect(
      snapshotNotes({ truth_status: "recovered", recovered_at: null }),
    ).toEqual([expect.objectContaining({ text: "Recovered" })]);
    expect(snapshotNotes(null)).toEqual([]);
  });
});

describe("leadEventId", () => {
  it("is the cause, else the first measured part", () => {
    expect(leadEventId({ cause_event_id: "a" })).toBe("a");
    expect(
      leadEventId({
        cause_event_id: null,
        waterfall: [
          { kind: "anchor", label: "Before", value: 1 },
          { kind: "step", event_id: "b", d: -1 },
        ],
      }),
    ).toBe("b");
    expect(leadEventId({ waterfall: null })).toBeNull();
  });
});

describe("numbers and words", () => {
  it.each([
    [61, "%", "61%"],
    [4.25, "%", "4.3%"],
    [1240, "ms", "1,240 ms"],
    [0.0421, "USD", "$0.042"],
    [12, "spans", "12"],
    [null, "%", "–"],
    [Number.NaN, "%", "–"],
  ])("formats %s %s as %s", (value, unit, text) => {
    expect(formatValue(value, unit)).toBe(text);
  });

  it("counts words the way the budget does", () => {
    expect(countWords("< 1 in 10,000")).toBe(3);
    expect(countWords("±2.4 points · likely range")).toBe(4);
    expect(countWords("")).toBe(0);
  });

  it("knows which way is worse", () => {
    expect(changeIsWorse({ metric: { type: "eval_metric" } }, -3)).toBe(true);
    expect(
      changeIsWorse(
        { metric: { type: "system_metric", id: "error_rate" } },
        -3,
      ),
    ).toBe(false);
    expect(
      changeIsWorse({ metric: { type: "system_metric", id: "span_count" } }, 3),
    ).toBeNull();
    expect(changeIsWorse(null, null)).toBeNull();
  });

  it("asks the question the snapshot can answer", () => {
    expect(questionOf(explanation())).toBe("Why did Task completion drop?");
    expect(
      questionOf(
        explanation({ result: { change: { onset: null, is_noise: true } } }),
      ),
    ).toBe("Did Task completion change?");
    expect(questionOf({ request: { label: "cost" }, result: {} })).toBe(
      "Why did cost change?",
    );
    expect(questionOf(null)).toBe("Why did this number change?");
  });

  it("says the slowest 1 in 20 where the saved label says p95", () => {
    const slow = {
      request: {
        metric: { type: "system_metric", id: "latency_p95" },
        label: "p95 latency",
      },
      result: {},
    };
    expect(metricLabel(slow)).toBe("latency (slowest 1 in 20)");
    expect(questionOf(slow)).toBe("Why did latency (slowest 1 in 20) change?");
    expect(
      metricLabel({
        request: { metric: { type: "system_metric", id: "error_rate" } },
        label: "error rate",
      }),
    ).toBe("error rate");
    expect(metricLabel(null)).toBe("");
  });
});

describe("oddsTiles", () => {
  it("shows the chance of noise and the likely range", () => {
    expect(oddsTiles(explanation().result)).toEqual([
      expect.objectContaining({
        value: "< 1 in 10,000",
        label: "Chance of noise",
      }),
      expect.objectContaining({ value: "±2.4 points", label: "Likely range" }),
    ]);
  });

  it("shows the normal range when nothing moved", () => {
    const result = {
      series: { unit: "ms" },
      odds: { p: 0.4, bucket: "1 in 2", lo: 900, hi: 1300, inside: true },
    };
    expect(oddsTiles(result).map((t) => [t.value, t.label])).toEqual([
      ["1 in 2", "Chance of noise"],
      ["900 ms–1,300 ms", "Normal range"],
    ]);
  });

  it.each([null, undefined, "1 in 20", {}])("shows nothing for %j", (odds) => {
    expect(oddsTiles({ odds })).toEqual([]);
  });
});

describe("forkChartModel", () => {
  it("forks at the onset into the two groups' levels with their ranges", () => {
    const model = forkChartModel(explanation().result);
    const byRole = Object.fromEntries(model.series.map((s) => [s.role, s]));
    const onset = Date.parse("2026-11-24T22:00:00+00:00");
    expect(model.onset).toBe(onset);
    expect(byRole.with.data.map((p) => p.y)).toEqual([55, 55]);
    expect(byRole.with.data[0].x).toBe(onset);
    expect(byRole.without.data.map((p) => p.y)).toEqual([91, 91]);
    const [withLo, withHi] = byRole.withRange.data[0].y;
    const [withoutLo, withoutHi] = byRole.withoutRange.data[0].y;
    expect(withLo).toBeCloseTo(53.1);
    expect(withHi).toBeCloseTo(56.9);
    expect(withoutLo).toBeCloseTo(89.6);
    expect(withoutHi).toBeCloseTo(92.4);
    expect(model.rollout).toEqual({
      from: onset,
      to: Date.parse("2026-11-25T02:00:00+00:00"),
      share: 0.84,
    });
  });

  // The lead change with its own hourly ramp; the series runs to Nov 26.
  const withRamp = (shares) => {
    const base = explanation().result;
    const first = Date.parse("2026-11-24T22:00:00+00:00");
    const ramp = shares.map((share, i) => ({
      t: new Date(first + i * 3600 * 1000).toISOString(),
      share,
    }));
    return {
      ...base,
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT ? { ...event, ramp } : event,
      ),
    };
  };
  const hour = (h) => Date.parse("2026-11-24T22:00:00+00:00") + h * 3600000;

  it("ends the rollout where it peaked for a change rolled back to 0", () => {
    const model = forkChartModel(withRamp([0.2, 0.5, 0.84, 0.84, 0, 0, 0]));
    expect(model.rollout).toEqual({ from: hour(0), to: hour(2), share: 0.84 });
  });

  it("keeps the label at the peak for a quiet last hour", () => {
    const model = forkChartModel(withRamp([0.2, 0.6, 0.84, 0.86, 0.31]));
    expect(model.rollout).toEqual({ from: hour(0), to: hour(2), share: 0.86 });
  });

  it("gives a change at its peak in its first hour that hour's width", () => {
    const model = forkChartModel(withRamp([0.9, 0.9, 0]));
    expect(model.rollout).toEqual({ from: hour(0), to: hour(1), share: 0.9 });
  });

  it("draws no rollout for a change that never reached a real share", () => {
    expect(forkChartModel(withRamp([0.01, 0, 0])).rollout).toBeNull();
    expect(forkChartModel(withRamp([0, 0])).rollout).toBeNull();
  });

  it("reads the rollout only over the compared days", () => {
    const until = hour(2);
    expect(
      rolloutOf(
        [
          { t: new Date(hour(0)).toISOString(), share: 0.3 },
          { t: new Date(hour(1)).toISOString(), share: 0.4 },
          { t: new Date(hour(5)).toISOString(), share: 0.95 },
        ],
        until,
        hour(10),
      ),
    ).toEqual({ from: hour(0), to: hour(1), share: 0.4 });
    expect(rolloutOf(null, until, hour(10))).toBeNull();
  });

  it("ends the levels where the comparison ended, not at the series' end", () => {
    const onset = Date.parse("2026-11-24T22:00:00+00:00");
    const base = explanation().result;
    const model = forkChartModel({
      ...base,
      series: {
        ...base.series,
        points: [
          ...base.series.points,
          { t: "2026-12-10T00:00:00+00:00", value: 60 },
        ],
      },
    });
    const byRole = Object.fromEntries(model.series.map((s) => [s.role, s]));
    const end = onset + COMPARE_AFTER_MS;
    for (const role of ["with", "without", "withRange", "withoutRange"]) {
      expect(byRole[role].data.map((p) => p.x)).toEqual([onset, end]);
    }
    // The overall line still runs to the series' end.
    expect(byRole.overall.data.at(-1).x).toBe(
      Date.parse("2026-12-10T00:00:00+00:00"),
    );
  });

  it("names the chart's series with fixed words, the legend with the label", () => {
    const model = forkChartModel(explanation().result);
    expect(model.series.map((s) => s.name)).toEqual([
      "This change range",
      "Other versions range",
      "Overall",
      "This change",
      "Other versions",
    ]);
    expect(model.forkLines[0].name).toBe("Prompt v2.4");
  });

  it("draws only the line without a comparison for the lead", () => {
    const model = forkChartModel(
      explanation({ result: { comparisons: {} } }).result,
    );
    expect(model.series.map((s) => s.role)).toEqual(["overall"]);
    expect(model.rollout).toBeNull();
  });

  it("draws the normal range when nothing moved", () => {
    const model = forkChartModel(
      explanation({
        result: {
          change: {
            onset: null,
            segments: [],
            normal_band: { lo: 80, hi: 95, method: "same_weekday_4w" },
            is_noise: true,
          },
        },
      }).result,
    );
    expect(model.series.map((s) => s.role)).toEqual(["normal", "overall"]);
    expect(model.band).toEqual({ lo: 80, hi: 95 });
  });

  it("writes the tooltip's time in UTC, and nothing for a bad one", () => {
    expect(tooltipWhen(Date.parse("2026-11-24T22:00:00+00:00"))).toBe(
      "Nov 24, 22:00 UTC",
    );
    expect(tooltipWhen(Number.NaN)).toBe("");
    expect(tooltipWhen(8.64e15 + 1)).toBe("");
  });

  it("is null with no points to draw", () => {
    expect(forkChartModel(null)).toBeNull();
    expect(
      forkChartModel({ series: { points: [{ t: "not a time", value: 1 }] } }),
    ).toBeNull();
  });

  it("names the other side for the lane", () => {
    const model = forkChartModel(explanation().result);
    expect(model.forkLines.map((l) => l.name)).toEqual([
      "Prompt v2.4",
      "Other versions",
    ]);
  });

  it("forks on the largest measured part when there is no single cause", () => {
    const base = explanation().result;
    const model = forkChartModel({
      ...base,
      cause_event_id: null,
      waterfall: [{ kind: "step", event_id: PROMPT_EVENT, d: -20 }],
    });
    expect(model.forkLines.map((l) => l.value)).toEqual([55, 91]);
  });
});
