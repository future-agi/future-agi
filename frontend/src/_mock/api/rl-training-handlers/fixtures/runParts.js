// scenarios/, pass-rules/, attempts/, runs/<run_ref>/logs/, attempts/<ref>/ and its log/ in
// the real shapes (simulate/serializers/rl_ui.py on release/2026-12-11).

const LONG_SCENARIO =
  "Passenger on a cancelled overnight connection asks to rebook onto a partner airline";

// A checkpoint name long enough to need the drawer subtitle's tooltip.
const LONG_CHECKPOINT =
  "ckpt-rebook-ppo-partner-airlines-overnight-connections-cancelled-flights-lr-3e-6-step-048000-final";

const minutesAgo = (minutes) =>
  new Date(Date.now() - minutes * 60_000).toISOString();

const failure = {
  rule: "confirms-fare",
  what: "Confirms the fare difference before rebooking",
  kind: "judge",
  missed: 4,
  sentence: "The agent states the fare difference and asks to go ahead.",
};

const scenario = (index, overrides = {}) => {
  const scored = 12 + index;
  const passed = 6 + index;
  return {
    scenario: `rebook-${index}`,
    title: `Rebook a delayed flight ${index}`,
    category: null,
    attempts: scored + (index % 3),
    scored,
    passed,
    not_scored: index % 3,
    pass_rate: Number((passed / scored).toFixed(4)),
    // Newest first: 1 passed, 0 failed, null not scored.
    last_20: Array.from(
      { length: 20 },
      (_, round) => [1, 0, 1, null][(round + index) % 4],
    ),
    most_common_failure: index % 2 ? failure : null,
    ...overrides,
  };
};

const page = (results) => ({
  count: results.length,
  page: 1,
  page_size: 200,
  results,
});

export const scenariosFixture = {
  full: page([scenario(1), scenario(2), scenario(3), scenario(4)]),
  long: page([
    scenario(1, {
      title: LONG_SCENARIO,
      passed: 0,
      scored: 0,
      not_scored: 10_400,
      pass_rate: null,
      last_20: Array(20).fill(null),
      most_common_failure: null,
    }),
    scenario(2, { title: `${LONG_SCENARIO} (2)`, passed: 1, scored: 1 }),
    scenario(3, { title: `${LONG_SCENARIO} (3)`, last_20: [] }),
  ]),
  empty: page([]),
  many: page(Array.from({ length: 60 }, (_, index) => scenario(index + 1))),
};

const passRule = (index, overrides = {}) => ({
  rule: `rule-${index}`,
  what: [
    "Confirms the fare",
    "Keeps the seat class",
    "Sends the new itinerary",
  ][index % 3],
  kind: index === 1 ? "code" : "judge",
  scenarios: 4,
  checked: 40,
  passed: 20 + index * 4,
  pass_rate: 0.5 + index * 0.1,
  common_sentence:
    index === 1 ? null : "The agent rebooked without saying the fare.",
  ...overrides,
});

export const passRulesFixture = {
  full: { results: [passRule(0), passRule(1), passRule(2)] },
  long: {
    results: [
      passRule(0, {
        what: `${LONG_SCENARIO}: rule`,
        pass_rate: 0,
        passed: 0,
        checked: 10_400,
      }),
      passRule(1, { pass_rate: 1, passed: 40 }),
      passRule(2, { what: "", pass_rate: null, passed: 0, checked: 0 }),
    ],
  },
  empty: { results: [] },
};

const RESULTS = ["passed", "failed", "not_scored"];
const REASONS = { not_scored: "grading_error", cancelled: "cancelled" };

// Even attempts ran an outside agent (s_), odd ones the agent hosted with us (e_).
const attemptRef = (index) =>
  `${index % 2 ? "e" : "s"}_7e9f1a2b-3c4d-4e5f-8a6b-${String(index).padStart(12, "0")}`;
const indexOf = (ref) => Number.parseInt(ref.slice(-12), 10) || 1;
// Every eighth attempt was cancelled; the rest go passed, failed, not scored.
const resultOf = (index) =>
  index % 8 === 0 ? "cancelled" : RESULTS[index % 3];

// Past the "many" fixture's last number, so every attempt opened in the past.
const OLDEST = 240;

const attempt = (index, overrides = {}) => {
  const result = resultOf(index);
  const round = Math.floor((index - 1) / 4) + 1;
  return {
    attempt_ref: attemptRef(index),
    kind: index % 2 ? "hosted_agent" : "outside_agent",
    number: index,
    round,
    checkpoint: `ckpt-${round * 100}`,
    scenario: `rebook-${(index % 4) + 1}`,
    title: `Rebook a delayed flight ${(index % 4) + 1}`,
    result,
    reward: result === "passed" ? 1 : result === "failed" ? 0 : null,
    status: result === "cancelled" ? "cancelled" : "complete",
    not_scored_reason: REASONS[result] ?? null,
    steps: 6,
    // Not priced on every fifth attempt, and on the seventh as the "0" an unpriced stack sends.
    credits: index === 7 ? "0" : index % 5 ? "0.1200" : null,
    // Numbered by opened_at, oldest first, as the backend numbers them.
    opened_at: minutesAgo((OLDEST - index) * 5),
    finished_at: minutesAgo((OLDEST - index) * 5 - 2),
    ...overrides,
  };
};

// The other outcomes rl_ui_runs.session_result maps: running (result and status both
// running), not started and grading error (not scored), and a step limit with a reward.
const OUTCOMES = [
  {
    result: "running",
    reward: null,
    status: "running",
    not_scored_reason: null,
    steps: 0,
    credits: null,
    finished_at: null,
  },
  {
    result: "not_scored",
    reward: null,
    status: "not_started",
    not_scored_reason: "grading_error",
    steps: 0,
    finished_at: null,
  },
  {
    result: "failed",
    reward: 0,
    status: "step_limit",
    not_scored_reason: null,
    steps: 10_400,
  },
  {
    result: "not_scored",
    reward: null,
    status: "grading_error",
    not_scored_reason: "grading_error",
    steps: 12,
  },
];

export const attemptsFixture = {
  full: [
    ...Array.from({ length: 24 }, (_, index) => attempt(index + 1)),
    ...OUTCOMES.map((outcome, index) => attempt(25 + index, outcome)),
  ],
  long: Array.from({ length: 12 }, (_, index) =>
    attempt(index + 1, {
      title: LONG_SCENARIO,
      result: "not_scored",
      reward: null,
      not_scored_reason:
        index === 1
          ? null
          : `The trainer closed the session: ${LONG_SCENARIO.toLowerCase()} ran past the 4 hour limit.`,
      round: null,
      checkpoint: index === 0 ? LONG_CHECKPOINT : null,
      credits: null,
    }),
  ),
  empty: [],
  // More than one page of the API's largest (200).
  many: Array.from({ length: 230 }, (_, index) => attempt(index + 1)),
};

const LONG_ARGS = {
  booking_reference: "QX7P2M",
  passengers: Array.from({ length: 6 }, (_, index) => ({
    name: `Passenger ${index + 1}`,
    seat_class: "economy",
    loyalty_number: `FF-${"9".repeat(24)}-${index}`,
  })),
};

const LONG_OUTPUT = {
  status: "delayed",
  options: Array.from({ length: 8 }, (_, index) => ({
    flight: `QX${400 + index}`,
    departs: `2026-12-1${index}T18:40:00Z`,
    fare_difference: 0,
    note: "Partner airline seat held for 20 minutes, then released",
  })),
};

const replay = (long) => [
  {
    role: "customer",
    text: "My flight was delayed and I will miss my connection.",
  },
  { role: "agent", text: "Let me look up your booking." },
  {
    role: "tool",
    tool: "find_booking",
    arguments: long ? LONG_ARGS : { booking_reference: "QX7P2M" },
    ok: true,
    output: long ? LONG_OUTPUT : { status: "delayed" },
  },
  {
    role: "agent",
    text: "I can rebook you on the 18:40. The fare difference is 0.",
  },
  { role: "customer", text: "Yes, please rebook me." },
];

// Before #9036: arguments {}, the output a string and the customer's line raw JSON.
const replayBefore9036 = [
  {
    role: "customer",
    text: "My flight was delayed and I will miss my connection.",
  },
  {
    role: "tool",
    tool: "find_booking",
    arguments: {},
    ok: false,
    output: '{"error": "booking not found"}',
  },
  {
    role: "customer",
    text: '{"result": null, "customer": "Yes, please rebook me.", "conversation_ended": false}',
  },
];

// The attempt behind a row: the same row the list sends (outcomes included), else its index
// says its result and kind, as the list does. Attempt 4 predates #9036 (no has_log, the old
// replay shape) and kept no log; attempt 6 has none either.
export const attemptDetail = (ref, mode) => {
  const index = indexOf(ref);
  const row =
    (attemptsFixture[mode] ?? attemptsFixture.full).find(
      (one) => one.attempt_ref === ref,
    ) ?? attempt(index);
  const long = mode === "long";
  const result = long ? "not_scored" : row.result;
  const scored = result === "passed" || result === "failed";
  const old = index === 4;
  const body = {
    attempt_ref: ref,
    kind: row.kind,
    scenario: row.scenario,
    title: long ? LONG_SCENARIO : row.title,
    result,
    reward: scored ? row.reward : null,
    reward_version: "futureagi.reward.v1",
    credits: row.credits,
    round: row.round,
    checkpoint: long ? LONG_CHECKPOINT : row.checkpoint,
    run_ref: "tr_2a4c6e80-1b3d-4f5a-8c7e-000000000003",
    // Not graded, so no rule was checked.
    rules: scored
      ? [
          {
            rule: "rule-0",
            what: "Confirms the fare",
            kind: "judge",
            held: true,
            sentence: null,
          },
          {
            rule: "rule-1",
            what: "Keeps the seat class",
            kind: "code",
            held: result === "passed",
            sentence:
              result === "passed" ? null : "The new seat is a lower class.",
          },
          {
            rule: "rule-2",
            what: "Sends the new itinerary",
            kind: "judge",
            held: null,
            sentence: null,
          },
        ]
      : [],
    // Nothing sent yet: no replay.
    // A not-started attempt sent nothing; a running one is part way through.
    replay:
      mode === "empty" || row.status === "not_started"
        ? []
        : old
          ? replayBefore9036
          : replay(long).slice(0, row.status === "running" ? 2 : undefined),
    not_scored_reason: long
      ? attemptsFixture.long[index - 1]?.not_scored_reason ?? null
      : row.not_scored_reason,
    has_log: index !== 6 && row.status !== "not_started",
  };
  if (old) delete body.has_log;
  return body;
};

// attempts/<ref>/log/: null for an attempt that kept none (its read answers 404 log_not_kept).
export const attemptLog = (ref, mode) => {
  const index = indexOf(ref);
  if (mode === "empty" || index === 4 || index === 6) return null;
  if (mode === "long") {
    return {
      lines: Array.from({ length: 200 }, (_, line) => ({
        at: minutesAgo(200 - line),
        level: line % 50 === 49 ? "error" : "info",
        text: `Step ${line + 1}: ${JSON.stringify(LONG_ARGS)}`,
      })),
      truncated: true,
    };
  }
  return {
    lines: [
      { at: minutesAgo(6), level: "info", text: "find_booking called" },
      {
        at: minutesAgo(5),
        level: resultOf(index) === "not_scored" ? "error" : "info",
        text:
          resultOf(index) === "not_scored"
            ? "Grader timed out"
            : `Episode started on rebook-${(index % 4) + 1}`,
      },
      { at: null, level: "info", text: "Graded" },
    ],
    truncated: false,
  };
};

const logRow = (index, overrides = {}) => ({
  attempt_ref: attemptRef(index),
  scenario: `rebook-${(index % 4) + 1}`,
  result: resultOf(index),
  errors: resultOf(index) === "not_scored" ? 1 : 0,
  finished_at: minutesAgo((OLDEST - index) * 5 - 2),
  ...overrides,
});

export const runLogsFixture = {
  full: page([logRow(1), logRow(2), logRow(3), logRow(5)]),
  long: page([logRow(1, { scenario: LONG_SCENARIO, errors: 4 })]),
  empty: page([]),
  // More than one page of the API's largest (200).
  many: page(Array.from({ length: 230 }, (_, index) => logRow(index + 1))),
};
