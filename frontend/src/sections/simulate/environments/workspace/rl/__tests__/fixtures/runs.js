// runs/ and runs/<run_ref>/ in the real shapes
// (simulate/serializers/rl_ui.py). Rates are 0-1; credits are decimal
// strings, null when the stack has no prices. Each row's lock and its held-out lock are
// null here.

const hoursAgo = (hours) =>
  new Date(Date.now() - hours * 3_600_000).toISOString();

const uuid = (index) =>
  `2a4c6e80-1b3d-4f5a-8c7e-${String(index).padStart(12, "0")}`;
const evaluationId = (index) =>
  `6f1e2d3c-4b5a-4968-8776-${String(index).padStart(12, "0")}`;

// The latest held-out evaluation of a run, as runs/ sends it.
const heldOut = {
  testing: (index) => ({
    evaluation_id: evaluationId(index),
    lock: null,
    state: "running",
    checkpoint: `ckpt-${index * 100}`,
    pass_rate: null,
    ci95: null,
    coverage_too_low: false,
  }),
  scored: (index, passRate = [0.5, 0.75, 0.9][index % 3]) => ({
    evaluation_id: evaluationId(index),
    lock: null,
    state: "finished",
    checkpoint: `ckpt-${index * 100}`,
    pass_rate: passRate,
    ci95: [Math.max(0, passRate - 0.3), Math.min(1, passRate + 0.2)],
    coverage_too_low: false,
  }),
  tooFew: (index) => ({
    evaluation_id: evaluationId(index),
    lock: null,
    state: "finished",
    checkpoint: `ckpt-${index * 100}`,
    pass_rate: null,
    ci95: null,
    coverage_too_low: true,
  }),
  failed: (index) => ({
    evaluation_id: evaluationId(index),
    lock: null,
    state: "failed",
    checkpoint: `ckpt-${index * 100}`,
    pass_rate: null,
    ci95: null,
    coverage_too_low: false,
  }),
};

const row = (index, overrides = {}) => {
  const scored = 118 + index * 7;
  const passed = 70 + index;
  return {
    run_ref: `tr_${uuid(index)}`,
    kind: "labelled",
    trains: index % 3 === 0 ? "model" : "agent",
    name: `rebook-ppo-${index}`,
    state: "finished",
    lock: null,
    rounds: 6,
    last_checkpoint: `ckpt-${index * 100}`,
    attempts: scored + (index % 4),
    scored,
    passed,
    not_scored: index % 4,
    training_pass_rate: Number((passed / scored).toFixed(4)),
    // Offset per run, so runs never draw the same line.
    trend: [0.42, 0.48, 0.51, 0.55, 0.58, 0.6].map((rate) =>
      Math.min(1, rate + index * 0.03),
    ),
    credits: (18.5 + index).toFixed(4),
    credits_partial: false,
    held_out: heldOut.scored(index),
    started_at: hoursAgo(index * 5 + 2),
    ended_at: hoursAgo(index * 5),
    ...overrides,
  };
};

const HELD_OUT_ORDER = [
  heldOut.testing,
  heldOut.scored,
  heldOut.tooFew,
  heldOut.failed,
  // Finished with no held-out test yet: Not scored.
  () => null,
];

// Attempts with no training_run label: one bucket, no rounds, no held-out score.
const untagged = {
  ...row(0),
  run_ref: "untagged",
  kind: "untagged",
  trains: "model",
  name: "Untagged attempts",
  state: "running",
  rounds: 0,
  last_checkpoint: null,
  trend: [],
  held_out: null,
  started_at: hoursAgo(1),
  ended_at: null,
};

const fullResults = [
  untagged,
  row(1, {
    state: "running",
    ended_at: null,
    rounds: 3,
    held_out: null,
    trend: [0.4, 0.46, 0.5],
    // Some of its attempts have no price yet.
    credits_partial: true,
  }),
  // A hosted run: the platform hosts the agent, and it trains no model.
  row(2, {
    run_ref: `hr_${uuid(2)}`,
    kind: "hosted",
    trains: "agent",
    name: "run 2a4c",
    // Not priced on this stack.
    credits: null,
    reward_versions: ["futureagi.reward.v1", "futureagi.reward.v2"],
  }),
  ...Array.from({ length: 10 }, (_, index) =>
    row(index + 3, {
      held_out: HELD_OUT_ORDER[index % HELD_OUT_ORDER.length](index + 3),
    }),
  ),
];

const LONG_RUN =
  "rebooking-ppo-sweep-lr3e-5-kl0.02-partner-fares-delayed-connections-final";

const longResults = [
  {
    ...untagged,
    attempts: 10_400,
    not_scored: 10_400,
    scored: 0,
    passed: 0,
    training_pass_rate: null,
  },
  row(1, {
    name: `${LONG_RUN}-a`,
    attempts: 0,
    scored: 0,
    passed: 0,
    not_scored: 0,
    training_pass_rate: null,
    trend: [],
  }),
  row(2, {
    name: `${LONG_RUN}-b`,
    attempts: 1,
    scored: 0,
    passed: 0,
    not_scored: 1,
    training_pass_rate: null,
  }),
  row(3, {
    name: `${LONG_RUN}-c`,
    attempts: 12_480,
    scored: 0,
    passed: 0,
    not_scored: 12_480,
    training_pass_rate: null,
    held_out: heldOut.scored(3, 0),
  }),
  row(4, {
    name: `${LONG_RUN}-d`,
    attempts: 10_012,
    scored: 10_012,
    passed: 10_012,
    not_scored: 0,
    training_pass_rate: 1,
    held_out: heldOut.scored(4, 1),
    // Many rounds, for the run view's curve.
    rounds: 40,
    trend: Array.from({ length: 40 }, (_, index) =>
      Math.min(1, 0.3 + index * 0.018),
    ),
  }),
  row(5, {
    name: `${LONG_RUN}-e`,
    rounds: 0,
    last_checkpoint: null,
    credits: null,
    training_pass_rate: null,
    held_out: null,
    trend: [],
  }),
];

export const runsFixture = {
  full: { results: fullResults },
  long: { results: longResults },
  // Long mode's runs on the lock before, more than one page of them, so Earlier locks pages.
  longEarlier: Array.from({ length: 12 }, (_, index) =>
    row(index + 20, { name: `${LONG_RUN}-old-${index + 1}` }),
  ),
  // Untagged attempts and one named run: nothing to compare yet.
  one: { results: fullResults.slice(0, 2) },
  empty: { results: [] },
};

// runs/<run_ref>/: the tiles, a row per round (per day for untagged attempts) and every
// held-out evaluation of the run.
export const runDetail = (run) => ({
  run_ref: run.run_ref,
  kind: run.kind,
  trains: run.trains,
  name: run.name,
  state: run.state,
  lock: run.lock,
  tiles: {
    training_pass_rate: run.training_pass_rate,
    attempts: run.attempts,
    not_scored: run.not_scored,
    credits: run.credits,
    credits_partial: run.credits_partial,
  },
  by_round:
    run.kind === "untagged"
      ? [
          {
            round: null,
            date: run.started_at.slice(0, 10),
            attempts: run.attempts,
            scored: run.scored,
            passed: run.passed,
            pass_rate: run.training_pass_rate,
            checkpoint: null,
          },
        ]
      : run.trend.map((rate, index) => ({
          round: index + 1,
          date: null,
          attempts: 20,
          scored: 20,
          passed: Math.round(rate * 20),
          pass_rate: rate,
          checkpoint: `ckpt-${(index + 1) * 100}`,
        })),
  held_out: run.held_out ? [run.held_out] : [],
});
