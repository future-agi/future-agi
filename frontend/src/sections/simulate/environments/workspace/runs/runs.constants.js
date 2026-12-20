import { stopChipOf } from "./runStop";

// Shared lifecycle mapping for the runs list and detail header.
const RUN_STATE = {
  pending: "queued",
  running: "running",
  // Every call has ended and their evals are still grading.
  evaluating: "grading",
  cancelling: "cancelling",
  completed: "finished",
  failed: "failed",
  cancelled: "cancelled",
};

export const runStateFor = (
  status,
  stop,
  outcomes,
  statusReason,
  capacityQueue,
) => {
  const state = RUN_STATE[status?.toLowerCase()];
  if (
    (state === "failed" || state === "cancelled") &&
    statusReason === "timed_out"
  ) {
    return "timed_out";
  }
  if (state === "cancelled" || state === "cancelling") {
    return stopChipOf(stop) || state;
  }
  if (
    (state === "queued" || state === "running") &&
    capacityQueue?.state === "waiting_for_capacity"
  ) {
    return "waiting_for_capacity";
  }
  if (
    state === "finished" &&
    outcomes &&
    (outcomes.errored ?? 0) > 0 &&
    (outcomes.passed ?? 0) === 0 &&
    (outcomes.failed ?? 0) === 0 &&
    (outcomes.connectedCalls ?? 0) === 0
  ) {
    return "error";
  }
  return state;
};

export const formatQueuePosition = (position) => {
  const n = Number(position);
  if (!Number.isInteger(n) || n < 1) return null;
  const mod100 = n % 100;
  const suffix =
    mod100 >= 11 && mod100 <= 13
      ? "th"
      : { 1: "st", 2: "nd", 3: "rd" }[n % 10] || "th";
  return `${n}${suffix} in line`;
};

export const formatWaitDuration = (seconds) => {
  if (
    seconds === null ||
    seconds === undefined ||
    typeof seconds === "boolean"
  ) {
    return null;
  }
  const n = Number(seconds);
  if (!Number.isFinite(n) || n <= 0) return null;
  const rounded = Math.round(n);
  if (rounded < 60) {
    return `${rounded} ${rounded === 1 ? "second" : "seconds"}`;
  }
  const totalMins = Math.round(rounded / 60);
  if (totalMins < 60) {
    return `${totalMins} ${totalMins === 1 ? "minute" : "minutes"}`;
  }
  const hours = Math.floor(totalMins / 60);
  const mins = totalMins % 60;
  if (mins > 0) {
    return `${hours} ${hours === 1 ? "hour" : "hours"} ${mins} ${mins === 1 ? "minute" : "minutes"}`;
  }
  return `${hours} ${hours === 1 ? "hour" : "hours"}`;
};

export const waitingCapacityLabel = (status, capacityQueue) => {
  if (status !== "waiting_for_capacity") return undefined;
  const pos = formatQueuePosition(capacityQueue?.position);
  return pos ? `Waiting for capacity · ${pos}` : "Waiting for capacity";
};

export const waitingCapacityTail = (reason) =>
  reason === "org_capacity"
    ? "Starts automatically when a slot frees up"
    : "Starts automatically when a sandbox frees up";

export const waitingCapacityTooltip = (reason) =>
  reason === "org_capacity"
    ? `Waiting for capacity for your organization. ${waitingCapacityTail(reason)}.`
    : `Waiting for capacity. ${waitingCapacityTail(reason)}.`;

// An eval's or CSAT's scoring state, as the v3 calls API sends it. `error` is
// what older payloads sent for a failed eval.
export const SCORING_STATUS = {
  PENDING: "pending",
  FAILED: "failed",
  ERROR: "error",
  TIMED_OUT: "timed_out",
  SKIPPED: "skipped",
};

// The statuses whose dot animates — a run in one of these phases is still
// moving, so the chip breathes.
export const LIVE_STATUSES = [
  "waiting_for_capacity",
  "running",
  "booting",
  "grading",
  "cancelling",
  "stop_requested",
];

// TestExecution lifecycle states that can still advance and need polling.
export const ACTIVE_EXECUTION_STATUSES = new Set([
  "pending",
  "running",
  "cancelling",
  "evaluating",
]);

// The subset a user can still stop — `cancelling` is already on its way out,
// and grading (`evaluating`) finishes on its own.
export const STOPPABLE_EXECUTION_STATUSES = new Set(["pending", "running"]);

// Stable hook for the pulsing dot so callers (and tests) can target it without
// depending on emotion's generated class name.
export const PULSING_DOT_CLASS = "sim-status-dot--pulse";

// The run status vocabulary: a label and the status role (theme.palette.status)
// each state takes. `flaky` and `unmeasured` are deliberately not danger: a
// flaky scenario disagreed with itself (the scenario is the problem, not the
// agent), and an unmeasured run means nothing upstream of the agent worked, so
// there is no verdict to blame the agent for. Roles follow src/utils/runStatus.
export const STATUS_META = {
  in_progress: { role: "info", label: "In progress" },
  inconclusive: { role: "neutral", label: "Inconclusive" },
  no_score: { role: "neutral", label: "No score" },
  not_applicable: { role: "neutral", label: "Not applicable" },
  not_started: { role: "neutral", label: "Not started" },
  queued: { role: "neutral", label: "Queued" },
  waiting_for_capacity: { role: "warning", label: "Waiting for capacity" },
  booting: { role: "info", label: "Provisioning" },
  running: { role: "info", label: "Running" },
  paused: { role: "warning", label: "Paused" },
  grading: { role: "info", label: "Grading" },
  passed: { role: "success", label: "Passed" },
  flaky: { role: "warning", label: "Flaky" },
  unmeasured: { role: "neutral", label: "Not measured" },
  // The run header's verdict for mixed results; an all-failed run reads
  // "Failed" instead.
  completed: { role: "neutral", label: "Completed" },
  // Shared lifecycle "Completed" for the runs list and detail header.
  finished: { role: "neutral", label: "Completed" },
  failed: { role: "danger", label: "Failed" },
  timed_out: { role: "danger", label: "Timed out" },
  error: { role: "danger", label: "Error" },
  // A stopped run until the backend confirms its sandbox is gone.
  cancelling: { role: "neutral", label: "Cancelling" },
  stop_requested: { role: "warning", label: "Stop requested" },
  stopped: { role: "neutral", label: "Stopped" },
  stop_unconfirmed: { role: "warning", label: "Stop not confirmed" },
  cleanup_failed: { role: "danger", label: "Cleanup failed" },
  cancelled: { role: "neutral", label: "Cancelled" },
};

// A scenario's result across its trials, as the server rolls it up: passed
// only when every scored trial passed, flaky when they disagree. Flaky is
// warning, never danger.
export const SCENARIO_RESULT_META = {
  passed: { role: "success", label: "Passed" },
  flaky: { role: "warning", label: "Flaky" },
  failed: { role: "danger", label: "Failed" },
  running: { role: "info", label: "Running" },
  not_scored: { role: "neutral", label: "Not scored" },
  not_run: { role: "neutral", label: "Not run" },
};

// Trial dots past this many fold into "+N"; the hover still lists every trial.
export const MAX_TRIAL_DOTS = 10;

// A category colour from the design system's data palette
// (theme.palette.data, 8 colours), wrapped by index. Used for run identity and
// eval series, which are categories rather than statuses.
export const dataColor = (theme, index = 0) => {
  const palette = theme.palette.data;
  if (!palette?.length) return theme.palette.text.secondary;
  return palette[Math.max(0, index) % palette.length];
};

// Run identity colours, indexed by a run's place in the sequence (its ordinal
// minus one, wrapped). They are data-palette tokens (theme.palette.data[i]),
// written as the sx path "data.<i>" so a screen can use them as `color` or
// `bgcolor` without a theme in hand. Keyed off the ordinal, not the list
// position, so a run keeps the same letter and colour on the history list, the
// detail header and a comparison.
export const RUN_COLORS = Array.from({ length: 8 }, (_, i) => `data.${i}`);

// The identity colour for a run at a given 1-based ordinal. A missing or
// non-finite ordinal falls back to the first colour, so a caller never gets
// `undefined`.
const runColorIndex = (ordinal) => {
  const n = Number.isFinite(ordinal) ? ordinal : 1;
  return (Math.max(1, n) - 1) % RUN_COLORS.length;
};

export const runColor = (ordinal) => RUN_COLORS[runColorIndex(ordinal)];

// The same colour as a value, for helpers like alpha() that can't read an sx path.
export const runColorValue = (theme, ordinal) =>
  theme.palette.data[runColorIndex(ordinal)];

// The pass bar's two segments, as status roles.
export const PASS_BAR_ROLES = { passed: "success", failed: "danger" };
