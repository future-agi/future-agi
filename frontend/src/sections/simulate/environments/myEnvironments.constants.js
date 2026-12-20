export const AWAITING_APPROVAL_STAGE = "awaiting_approval";
export const AWAITING_USER_INPUT_STAGE = "awaiting_user_input";
export const READING_SOURCES_STAGE = "reading_sources";
export const APPLYING_SOURCES_STAGE = "applying_sources";
export const SOURCE_READ_FAILED_STAGE = "source_read_failed";
export const SOURCE_NEEDS_REPAIR_STAGE = "source_needs_repair";
export const SOURCE_REVIEW_STAGES = [
  "awaiting_source_review",
  "source_review_dispatch_pending",
  READING_SOURCES_STAGE,
  APPLYING_SOURCES_STAGE,
  SOURCE_READ_FAILED_STAGE,
  SOURCE_NEEDS_REPAIR_STAGE,
];
export const DESIGN_READING = "reading";

export const ENV_STATUS = {
  // A design, waiting for the person to approve it.
  AWAITING_APPROVAL: "awaiting_approval",
  WAITING_FOR_CAPACITY: "waiting_for_capacity",
  NEEDS_INPUT: "needs_input",
  NEEDS_REVIEW: "needs_review",
  NEEDS_CHANGES: "needs_changes",
  PARKED: "parked",
  READING: "reading",
  READING_SOURCES: "reading_sources",
  APPLYING_SOURCES: "applying_sources",
  ADDING_SOURCES: "adding_sources",
  SOURCE_FAILED: "source_failed",
  BUILDING: "building",
  NOT_RUN: "not_run",
  RUNNING: "running",
  FINALIZING: "finalizing",
  CANCELLING: "cancelling",
  CANCELLED: "cancelled",
  EXPIRED: "expired",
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
  ENV_STATUS.NEEDS_REVIEW,
  ENV_STATUS.READING,
  ENV_STATUS.READING_SOURCES,
  ENV_STATUS.APPLYING_SOURCES,
  ENV_STATUS.ADDING_SOURCES,
  ENV_STATUS.SOURCE_FAILED,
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
  needs_review: { label: "Needs review", role: "warning" },
  needs_changes: { label: "Needs changes", role: "warning" },
  parked: { label: "Paused", role: "warning" },
  reading: { label: "Reading the agent", role: "info" },
  reading_sources: { label: "Reading sources", role: "info" },
  applying_sources: { label: "Applying changes", role: "info" },
  adding_sources: { label: "Adding sources", role: "info" },
  source_failed: { label: "Source failed", role: "danger" },
  building: { label: "Building", role: "info" },
  // A design job drafting its proposal; the list still treats it as building.
  designing: { label: "Designing", role: "info" },
  not_run: { label: "Not run yet", role: "neutral" },
  running: { label: "Running", role: "info" },
  finalizing: { label: "Finalizing", role: "info" },
  cancelling: { label: "Cancelling", role: "neutral" },
  cancelled: { label: "Cancelled", role: "neutral" },
  expired: { label: "Expired", role: "warning" },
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
  retryBuild: "Retry build",
  run: "Run simulation",
  rerun: "Re-run simulation",
  delete: "Delete",
};

export const BUILDING_TOOLTIP = "Wait for setup to finish";
export const STALE_BUILD_TOOLTIP =
  "No build progress for over 24 hours. Open to retry.";
export const AWAITING_APPROVAL_TOOLTIP = "Approve its design first";
export const READING_AGENT_TOOLTIP =
  "Wait for the agent to finish being read";
export const READING_SOURCES_TOOLTIP = "Wait for sources to finish reading";
export const APPLYING_SOURCES_TOOLTIP =
  "Wait for source changes to finish applying";
export const ADDING_SOURCES_TOOLTIP = "Wait for sources to finish being added";
export const SOURCE_FAILED_TOOLTIP = "Fix or remove the failed source first";
export const NEEDS_REVIEW_TOOLTIP = "Finish reviewing sources first";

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
