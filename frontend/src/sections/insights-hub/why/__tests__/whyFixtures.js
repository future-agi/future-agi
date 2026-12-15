// Saved explanations shaped like GET /tracer/why/explanations/<id>/: the
// summary fields, the request, and the result the explain stage keeps.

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
