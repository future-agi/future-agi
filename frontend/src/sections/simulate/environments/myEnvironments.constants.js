export const AWAITING_APPROVAL_STAGE = "awaiting_approval";
export const AWAITING_USER_INPUT_STAGE = "awaiting_user_input";
export const DESIGN_READING = "reading";

export const ENV_STATUS = {
  // A design, waiting for the person to approve it.
  AWAITING_APPROVAL: "awaiting_approval",
  WAITING_FOR_CAPACITY: "waiting_for_capacity",
  NEEDS_INPUT: "needs_input",
  READING: "reading",
  BUILDING: "building",
  NOT_RUN: "not_run",
  RUNNING: "running",
  FINALIZING: "finalizing",
  CANCELLING: "cancelling",
  CANCELLED: "cancelled",
  PASSED: "passed",
  FAILED: "failed",
  READY: "ready",
};

// A design job's states before it builds, from the backend once it supports
// them: the list's `status` and the job's `status.stage`.
export const DESIGN_STATE = {
  DESIGNING: "designing",
  AWAITING_APPROVAL: "awaiting_approval",
};

// The unfinished values of the list endpoint's own status (building | running |
// completed | failed, from harness_environment.status_for). A cancel in flight
// stays building/running until it lands as failed, so these two cover it.
export const PARKED_REFETCH_MS = 30000;

export const LIVE_ENV_STATUSES = new Set([
  ENV_STATUS.AWAITING_APPROVAL,
  ENV_STATUS.WAITING_FOR_CAPACITY,
  ENV_STATUS.NEEDS_INPUT,
  ENV_STATUS.READING,
  ...Object.values(DESIGN_STATE),
  ENV_STATUS.BUILDING,
  ENV_STATUS.RUNNING,
]);

// An environment's build lifecycle, distinct from the run-state pill (ENV_STATUS
// above): "ready" once authoring finished, "failed" on a terminal build failure
// (a failed/canceled job stage), "building" while it is still deriving. The
// workspace and its LivePill key off this — see buildStatusFor() in
// helpers/harnessJobToRow.js for the single derivation from a job stage.
export const BUILD_STATUS = {
  READY: "ready",
  BUILDING: "building",
  NEEDS_INPUT: "needs_input",
  FAILED: "failed",
};

// The label and status role (theme.palette.status.<role>) of each run-state
// pill; StatusBadge turns the role into colours.
export const STATUS_META = {
  awaiting_approval: { label: "Awaiting approval", role: "warning" },
  waiting_for_capacity: { label: "Waiting for capacity", role: "warning" },
  needs_input: { label: "Needs input", role: "warning" },
  reading: { label: "Reading the agent", role: "info" },
  building: { label: "Building", role: "info" },
  // A design job drafting its proposal; the list still treats it as building.
  designing: { label: "Designing", role: "info" },
  not_run: { label: "Not run yet", role: "neutral" },
  running: { label: "Running", role: "info" },
  finalizing: { label: "Finalizing", role: "info" },
  cancelling: { label: "Cancelling", role: "neutral" },
  cancelled: { label: "Cancelled", role: "neutral" },
  passed: { label: "Passed", role: "success" },
  failed: { label: "Failed", role: "danger" },
  // Built and runnable.
  ready: { label: "Ready", role: "success" },
  // Preflight checks that don't apply to the current source (e.g. a repo source
  // has no hosted provider to reach). Same neutral as an un-run row.
  skipped: { label: "Skipped", role: "neutral" },
};

export const ROW_ACTION = { RUN: "run", DELETE: "delete" };

export const ROW_ACTION_LABEL = {
  open: "Open",
  run: "Run simulation",
  rerun: "Re-run simulation",
  delete: "Delete",
};

export const BUILDING_TOOLTIP = "Wait for setup to finish";
export const AWAITING_APPROVAL_TOOLTIP = "Approve its design first";

export const DELETE_DIALOG_COPY = {
  title: "Delete environment?",
  body: "and everything derived from it (scenarios, personas, evals, and run history) will be removed from this workspace. This cannot be undone.",
  cancel: "Cancel",
  confirm: "Delete",
};

// A delete refused while a version is locked: an admin can unlock it from there.
// ``pair`` names the unlocked versions, as LOCK_COPY does; null when unknown.
export const DELETE_REFUSAL_COPY = {
  unlock: "Unlock versions",
  unlocked: (label, pair) =>
    pair ? `Unlocked ${pair} (lock ${label}).` : `Unlocked lock ${label}.`,
};

// A field the list API doesn't send at all (not even as null). Cells draw a
// "Coming soon" chip for it; a field sent as null draws a dash instead.
export const NOT_PROVIDED = Symbol("not provided");

export const EMPTY_MESSAGE = "No environments yet";
export { ROW_HEIGHT } from "src/theme/sizes";
export const DEFAULT_PAGE_SIZE = 25;
