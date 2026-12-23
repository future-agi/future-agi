export {
  APPLYING_SOURCES_STAGE,
  AWAITING_APPROVAL_STAGE,
  AWAITING_USER_INPUT_STAGE,
  BUILD_STATUS,
  DESIGN_READING,
  DESIGN_STATE,
  ENV_STATUS,
  LIVE_ENV_STATUSES,
  NOT_PROVIDED,
  PARKED_REFETCH_MS,
  READING_SOURCES_STAGE,
  SOURCE_NEEDS_REPAIR_STAGE,
  SOURCE_READ_FAILED_STAGE,
  SOURCE_REVIEW_STAGES,
} from "src/api/simulate-environments/environmentStatus";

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
  run: "Run simulation",
  rerun: "Re-run simulation",
  delete: "Delete",
};

export const BUILDING_TOOLTIP = "Wait for setup to finish";
export const STALE_BUILD_TOOLTIP =
  "No build progress for over 24 hours. Open it to stop and try again.";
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

export const EMPTY_MESSAGE = "No environments yet";
export { ROW_HEIGHT } from "src/theme/sizes";
export const DEFAULT_PAGE_SIZE = 25;
