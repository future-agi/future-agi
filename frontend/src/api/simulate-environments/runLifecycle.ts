// Shared lifecycle mapping for the runs list and detail header.
const RUN_STATE: Record<string, string> = {
  pending: "queued",
  running: "running",
  // Every call has ended and their evals are still grading.
  evaluating: "grading",
  cancelling: "cancelling",
  completed: "finished",
  failed: "failed",
  cancelled: "cancelled",
};

const STOP_CHIPS: Record<string, string> = {
  requested: "stop_requested",
  confirmed: "stopped",
  unconfirmed: "stop_unconfirmed",
  cleanup_failed: "cleanup_failed",
};

export const STOP_CHIP_STATUSES = new Set<string | null | undefined>(
  Object.values(STOP_CHIPS),
);

export const stopChipOf = (
  stop?: { status?: string | null } | null,
): string | null => STOP_CHIPS[stop?.status ?? ""] || null;

interface RunOutcomes {
  passed?: number | null;
  failed?: number | null;
  errored?: number | null;
  connectedCalls?: number | null;
}

export const runStateFor = (
  status?: string | null,
  stop?: { status?: string | null } | null,
  outcomes?: RunOutcomes | null,
  statusReason?: string | null,
  capacityQueue?: { state?: string | null } | null,
): string | undefined => {
  const state = RUN_STATE[status?.toLowerCase() ?? ""];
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

// An eval's or CSAT's scoring state, as the v3 calls API sends it. `error` is
// what older payloads sent for a failed eval.
export const SCORING_STATUS = {
  PENDING: "pending",
  FAILED: "failed",
  ERROR: "error",
  TIMED_OUT: "timed_out",
  SKIPPED: "skipped",
};

// TestExecution lifecycle states that can still advance and need polling.
export const ACTIVE_EXECUTION_STATUSES = new Set<string | null | undefined>([
  "pending",
  "running",
  "cancelling",
  "evaluating",
]);

// The subset a user can still stop: `cancelling` is already on its way out,
// and grading (`evaluating`) finishes on its own.
export const STOPPABLE_EXECUTION_STATUSES = new Set<string | null | undefined>([
  "pending",
  "running",
]);

// The same, in the words the executions list sends.
export const STOPPABLE_STATUSES = ["Evaluating", "Running", "Pending"];

export const RUN_STOP_STATUS = Object.freeze({
  REQUESTED: "requested",
  CONFIRMED: "confirmed",
  UNCONFIRMED: "unconfirmed",
  CLEANUP_FAILED: "cleanup_failed",
});

// A call's outcome while it is still under way (the server's `queued` and `in_progress`): its World state is not in yet.
export const TRIAL_UNDER_WAY = new Set<string | null | undefined>([
  "queued",
  "in_progress",
]);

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
export const runColorIndex = (ordinal?: number | null): number => {
  const n =
    typeof ordinal === "number" && Number.isFinite(ordinal) ? ordinal : 1;
  return (Math.max(1, n) - 1) % RUN_COLORS.length;
};

export const runColor = (ordinal?: number | null): string =>
  RUN_COLORS[runColorIndex(ordinal)];
