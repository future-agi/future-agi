import {
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import {
  RUN_SHARE_ERROR_CODE,
  RUN_SHARE_EXPIRY_DAYS,
} from "src/api/simulate-environments/runShare";

export const RUN_SHARE_EXPIRY_SELECT_NONE = "never";

export const RUN_SHARE_EXPIRY_OPTIONS = Object.freeze([
  {
    value: RUN_SHARE_EXPIRY_SELECT_NONE,
    days: RUN_SHARE_EXPIRY_DAYS.NEVER,
    label: "No expiration",
  },
  {
    value: String(RUN_SHARE_EXPIRY_DAYS.SEVEN_DAYS),
    days: RUN_SHARE_EXPIRY_DAYS.SEVEN_DAYS,
    label: "7 days",
  },
  {
    value: String(RUN_SHARE_EXPIRY_DAYS.THIRTY_DAYS),
    days: RUN_SHARE_EXPIRY_DAYS.THIRTY_DAYS,
    label: "30 days",
  },
  {
    value: String(RUN_SHARE_EXPIRY_DAYS.NINETY_DAYS),
    days: RUN_SHARE_EXPIRY_DAYS.NINETY_DAYS,
    label: "90 days",
  },
]);

export const SHARED_TRIAL_FILTER = Object.freeze({
  ALL: "all",
  PASSED: "passed",
  FAILED: "failed",
  NOT_SCORED: "not_scored",
  INTERRUPTED: "interrupted",
  NOT_STARTED: "not_started",
  CRITICAL: "critical",
});

export const SHARED_RUN_STATUS_META = Object.freeze({
  [LIVE_RUN_STATUS.COMPLETED]: { role: "neutral", label: "Completed" },
  [LIVE_RUN_STATUS.FAILED]: { role: "danger", label: "Failed" },
  [LIVE_RUN_STATUS.STOPPED]: { role: "neutral", label: "Stopped" },
  [LIVE_RUN_STATUS.STOP_UNCONFIRMED]: {
    role: "warning",
    label: "Stop not confirmed",
  },
  [LIVE_RUN_STATUS.CLEANUP_FAILED]: {
    role: "danger",
    label: "Cleanup failed",
  },
  [LIVE_RUN_STATUS.INTERRUPTED]: { role: "warning", label: "Interrupted" },
  [LIVE_RUN_STATUS.QUEUED]: { role: "neutral", label: "Queued" },
  [LIVE_RUN_STATUS.RUNNING]: { role: "info", label: "Running" },
  [LIVE_RUN_STATUS.STOP_REQUESTED]: {
    role: "warning",
    label: "Stop requested",
  },
});

export const SHARED_TRIAL_STATE_META = Object.freeze({
  [LIVE_TRIAL_STATE.DONE]: { role: "neutral", label: "Done" },
  [LIVE_TRIAL_STATE.INTERRUPTED]: { role: "warning", label: "Interrupted" },
  [LIVE_TRIAL_STATE.NOT_STARTED]: { role: "neutral", label: "Not started" },
  [LIVE_TRIAL_STATE.QUEUED]: { role: "neutral", label: "Queued" },
  [LIVE_TRIAL_STATE.RUNNING]: { role: "info", label: "Running" },
  [LIVE_TRIAL_STATE.GRADING]: { role: "info", label: "Grading" },
});

export const SHARED_TRIAL_VERDICT_META = Object.freeze({
  [LIVE_TRIAL_VERDICT.PASSED]: { role: "success", label: "Passed" },
  [LIVE_TRIAL_VERDICT.FAILED]: { role: "danger", label: "Failed" },
  [LIVE_TRIAL_VERDICT.UNMEASURED]: { role: "neutral", label: "Not scored" },
});

export const RUN_SHARE_ACTION = Object.freeze({
  LOAD: "load",
  CREATE: "create",
  REVOKE: "revoke",
});

export const RUN_SHARE_COPY = Object.freeze({
  button: {
    label: "Share",
    tooltipFinished: "Share read-only run report",
    tooltipActive: "Finish or stop this run before sharing",
    tooltipViewer: "View run share link",
  },
  dialog: {
    title: "Share run report",
    loadingLabel: "Checking share link...",
    creatingLabel: "Creating share link...",
    revokingLabel: "Revoking share link...",
    emptyLinkLabel: "No active share link yet",
    activeRunNotice:
      "Only finished runs can be shared. Wait until this run ends to create a report link.",
    readOnlyHeading: "Read-only public report",
    readOnlyDescription:
      "Anyone with the link can view finished results without signing in. Stop, Run again, and Listen live controls are never shown.",
    activeStatusLabel: "Active read-only link",
    expiryLabel: "Link expiration",
    createdPrefix: "Created",
    expiresPrefix: "Expires",
    neverExpires: "Does not expire",
    createButton: "Create share link",
    creatingButton: "Creating...",
    rotateButton: "Replace link",
    rotatingButton: "Replacing...",
    revokeButton: "Revoke link",
    revokingButton: "Revoking...",
    openReportButton: "Open report",
    viewerHint: "Only editors can create or revoke share links.",
    retryAction: "Retry",
    createdToast: "Share link created",
    rotatedToast: "New share link created. Previous link was revoked.",
    revokedToast: "Share link revoked",
  },
  report: {
    documentTitlePrefix: "Shared Run Report",
    notFoundTitle: "Shared run report not found",
    notFoundDescription:
      "This link may have been revoked, expired, or never existed.",
    loadErrorTitle: "Unable to load shared report",
    loadErrorDescription:
      "Something went wrong while loading this report. Try again in a moment.",
    retryButton: "Try again",
    brandLabel: "Future AGI · Simulation report",
    readOnlyBadge: "Read-only",
    sharedPrefix: "Shared",
    expiresPrefix: "Expires",
    runPrefix: "Run",
    passedSuffix: "passed",
    noScoredTrials: "No scored trials",
    evaluatedOfTotal: (done, total) => `${done} of ${total} evaluated`,
    metrics: {
      total: "Total",
      done: "Done",
      passed: "Passed",
      failed: "Failed",
      notScored: "Not scored",
      interrupted: "Interrupted",
      notStarted: "Not started",
    },
    critical: {
      title: "Critical scenarios",
      passedOfTotal: (passed, total) => `${passed}/${total} passed`,
      failedCount: (failed) => `${failed} failed`,
      unscoredCount: (count) => `${count} not evaluated`,
    },
    stops: {
      title: "Stop history",
      requestedAt: "Requested",
      confirmedAt: "Confirmed",
    },
    trials: {
      title: "Trials",
      searchPlaceholder: "Search scenarios, personas, or notes...",
      filters: {
        [SHARED_TRIAL_FILTER.ALL]: "All",
        [SHARED_TRIAL_FILTER.PASSED]: "Passed",
        [SHARED_TRIAL_FILTER.FAILED]: "Failed",
        [SHARED_TRIAL_FILTER.NOT_SCORED]: "Not scored",
        [SHARED_TRIAL_FILTER.INTERRUPTED]: "Interrupted",
        [SHARED_TRIAL_FILTER.NOT_STARTED]: "Not started",
        [SHARED_TRIAL_FILTER.CRITICAL]: "Critical",
      },
      columns: {
        scenario: "Scenario",
        state: "State",
        verdict: "Verdict",
        turns: "Turns",
        duration: "Duration",
        notes: "Notes",
      },
      trialIndexPrefix: "Trial",
      criticalBadge: "Critical",
      emptyTitle: "No trials recorded",
      emptyDescription: "This shared run does not contain any trial results.",
      noMatchTitle: "No matching trials",
      noMatchDescription: "Try clearing the search or choosing another filter.",
      clearFilters: "Clear filters",
    },
  },
});

export function describeRunShareError(error, action) {
  const status = error?.statusCode ?? error?.response?.status ?? error?.status;
  if (status === 401) {
    return "Your session has expired. Sign in again to manage share links.";
  }
  if (status === 403) {
    return "You don't have permission to manage share links for this run.";
  }
  if (status === 409) {
    return RUN_SHARE_COPY.dialog.activeRunNotice;
  }
  if (
    status === 404 &&
    error?.code === RUN_SHARE_ERROR_CODE.LIVE_VIEW_DISABLED
  ) {
    return "Run sharing isn't enabled for this workspace.";
  }
  if (action === RUN_SHARE_ACTION.CREATE) {
    return "Couldn't create a share link. Check your connection and try again.";
  }
  if (action === RUN_SHARE_ACTION.REVOKE) {
    return "Couldn't revoke the share link. Check your connection and try again.";
  }
  return "Couldn't load the share link. Check your connection and try again.";
}

export function selectValueToExpiryDays(value) {
  const match = RUN_SHARE_EXPIRY_OPTIONS.find(
    (option) => option.value === value,
  );
  return match ? match.days : RUN_SHARE_EXPIRY_DAYS.NEVER;
}
