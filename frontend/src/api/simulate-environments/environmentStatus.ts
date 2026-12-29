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

export const LIVE_ENV_STATUSES = new Set<string>([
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
// workspace and its LivePill key off this; see buildStatusFor() in
// harnessJobToRow.js for the single derivation from a job stage.
export const BUILD_STATUS = {
  READY: "ready",
  BUILDING: "building",
  NEEDS_INPUT: "needs_input",
  FAILED: "failed",
};

// A field the list API doesn't send at all (not even as null). Cells draw a
// "Coming soon" chip for it; a field sent as null draws a dash instead.
export const NOT_PROVIDED = Symbol("not provided");
