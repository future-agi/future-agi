// Saved explanations shaped like GET /tracer/why/explanations/<id>/: the
// summary fields, the request, and the result the explain stage keeps.

import toolControl from "./toolControl.json";

export const PROMPT_EVENT =
  "prompt:3f1c9a52-0000-4000-8000-000000000024:20261124T2210";
export const MODEL_EVENT = "model:claude-haiku-5-5:20261126T0900";

const lanesConnected = (connected) =>
  ["prompt", "model", "agent", "tool", "kb", "gateway", "eval", "traffic"].map(
    (source) => ({
      source,
      state: connected.includes(source) ? "connected" : "not_connected",
      origin: connected.includes(source) ? `span attribute ${source}` : "",
    }),
  );

const notConnected = (source) => ({
  source,
  origin: "",
  event_id: null,
  state: "not_connected",
  word: "Not connected",
});

// What the product has today: prompt and model are read, the six other
// lanes have no collector yet.
export const PROMPT_CAUSE_SOURCES = [
  {
    source: "prompt",
    origin: "span attribute prompt_version",
    event_id: PROMPT_EVENT,
    state: "cause",
    word: "Prompt v2.4, Nov 24",
  },
  {
    source: "model",
    origin: "span attribute model",
    event_id: MODEL_EVENT,
    state: "not_it",
    word: "claude-haiku-5-5, Nov 26",
  },
  notConnected("agent"),
  notConnected("tool"),
  notConnected("kb"),
  notConnected("gateway"),
  notConnected("eval"),
  notConnected("traffic"),
];

// Every state once (no change twice), in an order that is not the strip's.
export const ALL_STATES_SOURCES = [
  { source: "traffic", state: "no_change", word: "No change", origin: "x" },
  { source: "prompt", state: "partly", word: "Prompt v2.4, Nov 24" },
  { source: "agent", state: "not_connected", word: "Not connected" },
  {
    source: "kb",
    state: "not_tested",
    word: "Docs index, Nov 22, not checked",
  },
  { source: "eval", state: "after", word: "Tone v4, Nov 27, after it started" },
  { source: "model", state: "cause", word: "nova-3-medical, Nov 24" },
  { source: "gateway", state: "no_change", word: "No change" },
  { source: "tool", state: "not_it", word: "Refund tool, Nov 25" },
];

// The prompt change's old → new lines, as a list of `{ op, text }`.
export const PROMPT_DIFF = [
  { op: " ", text: "You are a support agent." },
  { op: "-", text: "Check the refund status before replying." },
  { op: "+", text: "Confirm the refund to the customer." },
];

// The other measures the compare stage keeps for a change: each group's
// value on the same days, in the measure's own unit.
export const ALSO_MOVED = [
  {
    metric: "error_rate",
    label: "Error rate",
    with: 4.3,
    without: 1.2,
    unit: "%",
  },
  {
    metric: "cost_per_trace",
    label: "Cost per trace",
    with: 0.042,
    without: 0.042,
    unit: "USD",
  },
];

// An earlier prompt version no change of the run names.
export const EARLIER_VERSION = "9a8b7c6d-0000-4000-8000-000000000023";

// The model change's two groups by the two prompt versions with the most
// traces on the same days, as the compare stage keeps them: the prompt
// version moves the number, the model does not. The model ran on too few
// traces of v2.4 for that cell to have a value.
export const MODEL_GRID = {
  by: "prompt",
  columns: [
    {
      level: EARLIER_VERSION,
      with: { value: 90, n: 60, ci: 4.1 },
      without: { value: 91, n: 250, ci: 2.3 },
    },
    {
      level: "3f1c9a52-0000-4000-8000-000000000024",
      with: null,
      without: { value: 55, n: 900, ci: 1.6 },
    },
  ],
};

// What each group of the model change ran on its own lane.
export const MODEL_SIDES = {
  by: "model",
  with_dist: { "anthropic/claude-haiku-5-5": 1 },
  without_dist: { "openai/gpt-5.1-mini": 1 },
};

// A release recorded as a marker, landed after the number started to move.
export const AGENT_AFTER = "agent:release-42:7c1d2e3f:20261127T1000";
export const AGENT_AFTER_EVENT = {
  id: AGENT_AFTER,
  kind: "agent",
  at: "2026-11-27T10:00:00+00:00",
  label: "release-42",
  ramp: null,
  origin: "from release markers",
  ref: "7c1d2e3f-0000-4000-8000-000000000042",
  diff: null,
};
export const AGENT_AFTER_SOURCE = {
  source: "agent",
  origin: "from release markers",
  event_id: AGENT_AFTER,
  state: "after",
  word: "release-42, Nov 27, after it started",
};

// A tool that got slower, as the tool lane keeps it: the slowest 1 in 20
// calls per hour either side of its step, and each side's level.
export const TOOL_EVENT = "tool:refund_lookup:latency:20261124T2200";
const toolHour = (t, p95, n = 40) => ({ t, n, errors: 0, p95_ms: p95 });
export const TOOL_EVENT_ROW = {
  id: TOOL_EVENT,
  kind: "tool",
  at: "2026-11-24T22:00:00+00:00",
  label: "refund_lookup slower",
  ramp: null,
  origin: "from tool spans",
  ref: "refund_lookup",
  diff: {
    tool: "refund_lookup",
    metric: "latency",
    before: { n: 120, error_rate: 0, p95_ms: 1200 },
    after: { n: 120, error_rate: 0, p95_ms: 3100 },
    series: [
      toolHour("2026-11-24T19:00:00+00:00", 1180),
      toolHour("2026-11-24T20:00:00+00:00", 1220),
      toolHour("2026-11-24T21:00:00+00:00", 1200),
      toolHour("2026-11-24T22:00:00+00:00", 2980),
      toolHour("2026-11-24T23:00:00+00:00", 3050),
      // Too few calls to read: left out of the picture.
      toolHour("2026-11-25T00:00:00+00:00", 9000, 3),
      toolHour("2026-11-25T01:00:00+00:00", 3150),
    ],
  },
};
// The tool's lane row when the run ruled it out because the sessions
// without the prompt change held.
export const TOOL_HELD_SOURCE = toolControl.source;

/** The prompt cause, with a tool change in the tool lane. */
export function toolExplanation({
  source = TOOL_HELD_SOURCE,
  event = TOOL_EVENT_ROW,
} = {}) {
  const base = explanation().result;
  return explanation({
    result: {
      events: [...base.events, event],
      // The prompt change's comparison, its side without the change with the
      // hours those sessions were observed in, as the backend saves it.
      comparisons: {
        ...base.comparisons,
        [PROMPT_EVENT]: {
          ...base.comparisons[PROMPT_EVENT],
          without: toolControl.without,
        },
      },
      sources: base.sources.map((row) =>
        row.source === "tool" ? source : row,
      ),
    },
  });
}

/** Nothing moved: the number inside its normal range. */
export function noiseExplanation(method = "same_weekday_4w") {
  return explanation({
    result: {
      series: {
        unit: "%",
        points: [
          { t: "2026-11-23T00:00:00+00:00", value: 88, n: 120 },
          { t: "2026-11-24T00:00:00+00:00", value: 86, n: 118 },
          { t: "2026-11-25T00:00:00+00:00", value: 90, n: 130 },
          { t: "2026-11-26T00:00:00+00:00", value: 87, n: 126 },
        ],
      },
      change: {
        onset: null,
        segments: [],
        normal_band: { lo: 80, hi: 95, method },
        is_noise: true,
      },
      comparisons: {},
      cause_event_id: null,
    },
  });
}

// The waterfall the explain stage keeps: Before, the cause's part, the
// rest not explained, After. The parts are not rounded.
export const PROMPT_WATERFALL = [
  { kind: "anchor", label: "Before", value: 92 },
  {
    kind: "step",
    label: "Prompt v2.4",
    d: -30.24,
    event_id: PROMPT_EVENT,
    source: "prompt",
  },
  { kind: "rest", label: "Not explained", d: -0.76, leads: null },
  { kind: "anchor", label: "After", value: 61 },
];

const segment = (key, r0, r1, contribution, shown, extra = {}) => ({
  key,
  kind: "value",
  n0: 400,
  n1: 420,
  w0: 0.3,
  w1: 0.3,
  r0,
  r1,
  change: r1 - r0,
  range: 4.1,
  mix: 0,
  behaviour: contribution,
  contribution,
  contribution_display: shown,
  worst: false,
  ...extra,
});

// The split by service the decompose stage keeps: four rows the most
// uneven first (checkout is the worst) and the Other row for the rest.
export function serviceSplit(split = {}, rest = {}) {
  return {
    segment_key: "service_name",
    reason: null,
    split: {
      unit: "%",
      before: 92.1,
      after: 60.9,
      delta: -31.2,
      delta_display: -31,
      digits: 0,
      mix_part: -0.4,
      behaviour_part: -30.8,
      counterfactual_value: 61.3,
      even: false,
      worst: "checkout",
      score: 40.2,
      folded: false,
      segments: [
        segment("checkout", 92, 55, -13.8, -14, { worst: true }),
        segment("refunds", 91, 63, -9.1, -9),
        segment("orders", 93, 66, -6.2, -6),
        segment(null, 90, 70, -1.4, -1, { kind: "not_set" }),
        segment(null, 92, 70, -0.7, -1, { kind: "other", range: null }),
      ],
      ...split,
    },
    ...rest,
  };
}

/** A split whose values moved alike, for serviceSplit. */
export const EVEN_SPLIT = {
  even: true,
  worst: null,
  segments: [
    segment("checkout", 92, 60, -9.6, -10),
    segment("refunds", 91, 61, -9, -9),
    segment("orders", 93, 62, -9.3, -9),
    segment(null, 92, 61, -3.1, -3, { kind: "other", range: null }),
  ],
};

/**
 * What POST /tracer/why/decompose/ answers for a split by plan over the
 * same windows: three plans, the free plan the worst, and the Other row.
 */
export function planSplitResult(split = {}) {
  return {
    ...serviceSplit().split,
    worst: "free",
    score: 22.4,
    segments: [
      segment("free", 90, 48, -16.4, -16, { worst: true }),
      segment("plus", 93, 66, -8.1, -8),
      segment("pro", 94, 70, -6.0, -6),
      segment(null, 92, 70, -0.7, -1, { kind: "other", range: null }),
    ],
    factors: null,
    traces: null,
    ...split,
  };
}

/**
 * The explanation with what caused how much and where it dropped: the
 * prompt change carries its diff, the waterfall and the split are saved.
 */
export function breakdownExplanation({ result = {}, ...rest } = {}) {
  const base = explanation().result;
  return explanation({
    ...rest,
    result: {
      events: base.events.map((event) =>
        event.id === PROMPT_EVENT ? { ...event, diff: PROMPT_DIFF } : event,
      ),
      waterfall: PROMPT_WATERFALL,
      decompose: serviceSplit(),
      ...result,
    },
  });
}

export const COST_PROMPT_EVENT =
  "prompt:5b2e8d10-0000-4000-8000-000000000016:20261128T0900";
export const GATEWAY_EVENT = "gateway:long-run-route:20261128T0920";

const COST_METRIC = { type: "system_metric", id: "cost" };

/**
 * The cost split the decompose stage keeps for cost: no rows, cost per run
 * before and after, and its two factors, tokens per run +9% and price per
 * token +12%, which multiply into the whole change, +22%.
 */
export function costSplit(split = {}) {
  const factors = {
    tokens_per_trace: { before: 18400, after: 20056, change: 0.09 },
    cost_per_token: { before: 0.0000025, after: 0.0000028, change: 0.12 },
  };
  // Cost per run is tokens per run times price per token, on each side:
  // $0.046 before and $0.0561568 after.
  const perRun = (side) =>
    factors.tokens_per_trace[side] * factors.cost_per_token[side];
  const before = perRun("before");
  const after = perRun("after");
  return {
    segment_key: null,
    reason: null,
    split: {
      unit: "USD/trace",
      before,
      after,
      delta: after - before,
      delta_display: null,
      digits: 0,
      mix_part: null,
      behaviour_part: null,
      counterfactual_value: null,
      even: null,
      worst: null,
      score: null,
      folded: false,
      segments: [],
      factors,
      traces: { before: 4200, after: 4310 },
      ...split,
    },
  };
}

/**
 * Cost rose when a prompt change and a gateway route landed within the
 * hour, so no runs had one without the other: the overlap verdict, one
 * joint waterfall step for both, and the saved cost split.
 */
export function costOverlapExplanation({ result = {}, ...rest } = {}) {
  const base = explanation();
  return explanation({
    metric: COST_METRIC,
    label: "Cost",
    headline: "Can't separate yet: 2 changes landed together",
    confidence: "cant_separate",
    request: { ...base.request, metric: COST_METRIC, label: "Cost" },
    ...rest,
    result: {
      series: {
        unit: "USD",
        points: [
          { t: "2026-11-27T00:00:00+00:00", value: 0.05, n: 600 },
          { t: "2026-11-28T00:00:00+00:00", value: 0.051, n: 610 },
          { t: "2026-11-29T00:00:00+00:00", value: 0.061, n: 620 },
          { t: "2026-11-30T00:00:00+00:00", value: 0.061, n: 615 },
        ],
      },
      change: {
        ...base.result.change,
        onset: {
          t: "2026-11-28T09:00:00+00:00",
          direction: "up",
          delta: 0.011,
          p: 0.0004,
        },
        segments: [
          {
            start: "2026-11-18T00:00:00+00:00",
            end: "2026-11-28T09:00:00+00:00",
            mean: 0.05,
            ci_lo: 0.049,
            ci_hi: 0.051,
          },
          {
            start: "2026-11-28T09:00:00+00:00",
            end: "2026-12-02T00:00:00+00:00",
            mean: 0.061,
            ci_lo: 0.06,
            ci_hi: 0.062,
          },
        ],
      },
      lanes: lanesConnected(["prompt", "model", "gateway"]),
      events: [
        {
          id: COST_PROMPT_EVENT,
          kind: "prompt",
          at: "2026-11-28T09:00:00+00:00",
          label: "Prompt coder-v16",
          ramp: null,
          origin: "span attribute prompt_version",
          ref: "5b2e8d10-0000-4000-8000-000000000016",
          diff: null,
        },
        {
          id: GATEWAY_EVENT,
          kind: "gateway",
          at: "2026-11-28T09:20:00+00:00",
          label: "Long-run routing",
          ramp: null,
          origin: "from the gateway",
          ref: "long-run-route",
          diff: null,
        },
      ],
      comparisons: {},
      verdict: {
        kind: "overlap",
        headline: "Can't separate yet: 2 changes landed together",
        sentence:
          "Prompt coder-v16 and Long-run routing landed within an hour of each other, so no sessions ran with one and not the other.",
      },
      cause_event_id: null,
      confidence: "cant_separate",
      confidence_capped_by: [],
      odds: { p: 0.0004, bucket: "1 in 1,000" },
      sources: [
        {
          source: "prompt",
          origin: "span attribute prompt_version",
          event_id: COST_PROMPT_EVENT,
          state: "partly",
          word: "Prompt coder-v16, Nov 28",
        },
        {
          source: "model",
          origin: "span attribute model",
          event_id: null,
          state: "no_change",
          word: "No change",
        },
        notConnected("agent"),
        notConnected("tool"),
        notConnected("kb"),
        {
          source: "gateway",
          origin: "from the gateway",
          event_id: GATEWAY_EVENT,
          state: "partly",
          word: "Long-run routing, Nov 28",
        },
        notConnected("eval"),
        notConnected("traffic"),
      ],
      waterfall: [
        { kind: "anchor", label: "Before", value: 0.05 },
        {
          kind: "joint",
          label: "Prompt coder-v16 + Long-run routing",
          d: 0.011,
          event_ids: [COST_PROMPT_EVENT, GATEWAY_EVENT],
          sources: ["prompt", "gateway"],
        },
        { kind: "rest", label: "Not explained", d: 0, leads: null },
        { kind: "anchor", label: "After", value: 0.061 },
      ],
      decompose: costSplit(),
      ...result,
    },
  });
}

// A comparison around a release as the server saves it on the request: two
// 14-day sides, too short for the same-weekday baseline.
export const RELEASE_COMPARE = {
  mode: "before_marker",
  marker_id: "m1",
  name: "v1.4.2",
  at: "2026-11-28T10:00:00+00:00",
  before: {
    start: "2026-11-14T10:00:00+00:00",
    end: "2026-11-28T10:00:00+00:00",
  },
  after: {
    start: "2026-11-28T10:00:00+00:00",
    end: "2026-12-02T00:00:00+00:00",
  },
  baseline: "before_after",
};

// The row the server adds to the sources for that comparison.
export const BASELINE_SOURCE = {
  source: "baseline",
  state: "before_after",
  origin: "",
  event_id: null,
  word: "Before and after v1.4.2; fewer than four weeks before it, so no same-weekday baseline",
};

// Filters an explanation can be asked inside, as the server keeps them.
export const SCOPE_FILTERS = [
  { key: "attr:language", op: "eq", value: "Spanish" },
  { key: "service_name", op: "eq", value: "checkout" },
];

// A day of hourly ramp rows, every hour at `share`.
export const rampDay = (day, share) =>
  Array.from({ length: 24 }, (_, hour) => ({
    t: `${day}T${String(hour).padStart(2, "0")}:00:00+00:00`,
    share,
  }));

// The prompt change rolled out over three whole days, 20%, 50% and 80%,
// with the number on those days on the line 91 − 24 × share.
export const DOSE_RAMP = [
  ...rampDay("2026-11-25", 0.2),
  ...rampDay("2026-11-26", 0.5),
  ...rampDay("2026-11-27", 0.8),
];
export const DOSE_POINTS = [
  { t: "2026-11-23T00:00:00+00:00", value: 92, n: 120 },
  { t: "2026-11-24T00:00:00+00:00", value: 92, n: 118 },
  { t: "2026-11-25T00:00:00+00:00", value: 86.2, n: 130 },
  { t: "2026-11-26T00:00:00+00:00", value: 79, n: 126 },
  { t: "2026-11-27T00:00:00+00:00", value: 71.8, n: 124 },
];

/**
 * The breakdown explanation with the prompt change's ramp over three days,
 * so the cause row has a dose chart. Its series is daily, as its points are.
 */
export function doseExplanation({ result = {}, ...rest } = {}) {
  const base = breakdownExplanation();
  const comparisons = base.result.comparisons;
  return breakdownExplanation({
    request: {
      ...base.request,
      window: { ...base.request.window, bucket: "day" },
    },
    ...rest,
    result: {
      series: { unit: "%", points: DOSE_POINTS },
      events: base.result.events.map((event) =>
        event.id === PROMPT_EVENT ? { ...event, ramp: DOSE_RAMP } : event,
      ),
      // The same-days check agrees with the days: 91% without v2.4, 67%
      // with it, the ends of the line through DOSE_POINTS.
      comparisons: {
        ...comparisons,
        [PROMPT_EVENT]: {
          ...comparisons[PROMPT_EVENT],
          with: { ...comparisons[PROMPT_EVENT].with, value: 67 },
        },
      },
      ...result,
    },
  });
}

export function explanation({ result = {}, ...rest } = {}) {
  return {
    id: "e1",
    project_id: "p1",
    status: "completed",
    stage: "done",
    metric: { type: "eval_metric", id: "7d9f3c1e-0000-4000-8000-000000000001" },
    label: "Task completion",
    window: {},
    headline: "Prompt v2.4 · 30.2 of 31 points",
    family: "agent",
    confidence: "likely",
    truth_status: "still_true",
    truth_checked_at: "2026-12-02T00:00:00+00:00",
    recovered_at: null,
    snapshot_at: "2026-12-02T00:00:00+00:00",
    created_at: "2026-12-01T23:50:00+00:00",
    progress: { step: 7, steps: 7 },
    request: {
      metric: {
        type: "eval_metric",
        id: "7d9f3c1e-0000-4000-8000-000000000001",
        output: "pass_fail",
      },
      label: "Task completion",
      window: {
        start: "2026-11-18T00:00:00+00:00",
        end: "2026-12-02T00:00:00+00:00",
        bucket: "hour",
      },
      scope: {},
    },
    error: "",
    error_code: "",
    ...rest,
    result: {
      series: {
        unit: "%",
        points: [
          { t: "2026-11-23T00:00:00+00:00", value: 92, n: 120 },
          { t: "2026-11-24T00:00:00+00:00", value: 91, n: 118 },
          { t: "2026-11-25T00:00:00+00:00", value: 64, n: 130 },
          { t: "2026-11-26T00:00:00+00:00", value: 61, n: 126 },
        ],
      },
      change: {
        onset: {
          t: "2026-11-24T22:00:00+00:00",
          direction: "down",
          delta: -31,
          p: 0.00001,
        },
        segments: [
          {
            start: "2026-11-18T00:00:00+00:00",
            end: "2026-11-24T22:00:00+00:00",
            mean: 92,
            ci_lo: 91,
            ci_hi: 93,
          },
          {
            start: "2026-11-24T22:00:00+00:00",
            end: "2026-12-02T00:00:00+00:00",
            mean: 61,
            ci_lo: 60,
            ci_hi: 62,
          },
        ],
        normal_band: { lo: null, hi: null, method: "none" },
        is_noise: false,
      },
      lanes: lanesConnected(["prompt", "model"]),
      events: [
        {
          id: PROMPT_EVENT,
          kind: "prompt",
          at: "2026-11-24T22:10:00+00:00",
          label: "Prompt v2.4",
          ramp: [
            { t: "2026-11-24T22:00:00+00:00", share: 0.2 },
            { t: "2026-11-25T02:00:00+00:00", share: 0.84 },
            { t: "2026-11-25T03:00:00+00:00", share: 0.84 },
          ],
          origin: "span attribute prompt_version",
          ref: "3f1c9a52-0000-4000-8000-000000000024",
          diff: null,
          splits_traces: true,
        },
        {
          id: MODEL_EVENT,
          kind: "model",
          at: "2026-11-26T09:00:00+00:00",
          label: "claude-haiku-5-5",
          ramp: null,
          origin: "span attribute model",
          ref: "claude-haiku-5-5",
          diff: null,
          splits_traces: true,
        },
      ],
      comparisons: {
        [PROMPT_EVENT]: {
          with: { value: 55, n: 1200, items: 1200, ci: 1.9 },
          without: { value: 91, n: 310, items: 310, ci: 1.4 },
          effect: -36,
          p: 0.00001,
          share: 0.84,
        },
        [MODEL_EVENT]: {
          with: { value: 60, n: 240, items: 240, ci: 3.1 },
          without: { value: 61, n: 980, items: 980, ci: 1.5 },
          effect: -1,
          p: 0.6,
          share: 0.2,
        },
      },
      family: "agent",
      verdict: {
        kind: "cause",
        // What the engine writes for the prompt's part: its gap times its
        // share (−36 × 0.84 = −30.24) against the −31 change, each number
        // with three significant digits.
        headline: "Prompt v2.4 · 30.2 of 31 points",
        sentence:
          "Prompt v2.4 caused almost all of the drop: it landed Nov 24, 22:10 UTC.",
      },
      cause_event_id: PROMPT_EVENT,
      confidence: "likely",
      confidence_capped_by: [
        "agent",
        "tool",
        "kb",
        "gateway",
        "eval",
        "traffic",
      ],
      odds: {
        p: 0.00001,
        bucket: "< 1 in 10,000",
        range: 2.36,
        half_widths: { with: 1.9, without: 1.4 },
      },
      replay_confirmed: false,
      checks: [
        {
          id: "timing",
          label: "Timing fits",
          state: "pass",
          text: "Prompt v2.4 landed just before it moved.",
        },
        {
          id: "same_days",
          label: "Same days, side by side",
          state: "pass",
          text: "With it 55 vs without 91, same days.",
        },
        {
          id: "replay",
          label: "Replay",
          state: "not_available",
          text: "Replay is not available yet.",
        },
      ],
      sources: PROMPT_CAUSE_SOURCES,
      waterfall: [],
      ...result,
    },
  };
}

/** A saved comparison before release v1.4.2, as the server returns it. */
export function comparedExplanation() {
  const base = explanation();
  return explanation({
    request: {
      ...base.request,
      window: {
        start: RELEASE_COMPARE.before.start,
        end: RELEASE_COMPARE.after.end,
        bucket: "hour",
      },
      compare: RELEASE_COMPARE,
    },
    result: { sources: [...PROMPT_CAUSE_SOURCES, BASELINE_SOURCE] },
  });
}

/** A saved error-rate explanation asked inside SCOPE_FILTERS. */
export function scopedExplanation() {
  const base = explanation();
  return explanation({
    request: {
      ...base.request,
      metric: { type: "system_metric", id: "error_rate" },
      label: "error rate",
      scope: { filters: SCOPE_FILTERS },
    },
  });
}
