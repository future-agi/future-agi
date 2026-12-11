import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";

export const LIVE_TRIAL_QUERY_PARAM = "trial";

export const LIVE_FAILURE_DOMAIN = Object.freeze({
  AGENT: "agent",
  SIMULATOR: "simulator",
  ENVIRONMENT: "environment",
  CONNECTIVITY: "connectivity",
  INFRASTRUCTURE: "infrastructure",
  GRADING: "grading",
  PLATFORM_SYNC: "platform_sync",
  ARTIFACT: "artifact",
});

export const NON_AGENT_FAILURE_DOMAINS = new Set([
  LIVE_FAILURE_DOMAIN.SIMULATOR,
  LIVE_FAILURE_DOMAIN.ENVIRONMENT,
  LIVE_FAILURE_DOMAIN.CONNECTIVITY,
  LIVE_FAILURE_DOMAIN.INFRASTRUCTURE,
  LIVE_FAILURE_DOMAIN.GRADING,
  LIVE_FAILURE_DOMAIN.PLATFORM_SYNC,
  LIVE_FAILURE_DOMAIN.ARTIFACT,
]);

export const LIVE_SCENARIO_FILTER = Object.freeze({
  ALL: "all",
  RUNNING: "running",
  PASSED: "passed",
  FAILED: "failed",
  NOT_SCORED: "not_scored",
  INTERRUPTED: "interrupted",
  NOT_STARTED: "not_started",
  CRITICAL: "critical",
});

export const LIVE_SCENARIO_FILTER_OPTIONS = Object.freeze([
  Object.freeze({
    id: LIVE_SCENARIO_FILTER.ALL,
    label: "All",
    chipColor: "default",
  }),
  Object.freeze({
    id: LIVE_SCENARIO_FILTER.RUNNING,
    label: "Running",
    chipColor: "info",
  }),
  Object.freeze({
    id: LIVE_SCENARIO_FILTER.PASSED,
    label: "Passed",
    chipColor: "success",
  }),
  Object.freeze({
    id: LIVE_SCENARIO_FILTER.FAILED,
    label: "Failed",
    chipColor: "error",
  }),
  Object.freeze({
    id: LIVE_SCENARIO_FILTER.NOT_SCORED,
    label: "Not scored",
    chipColor: "default",
  }),
  Object.freeze({
    id: LIVE_SCENARIO_FILTER.INTERRUPTED,
    label: "Interrupted",
    chipColor: "warning",
  }),
  Object.freeze({
    id: LIVE_SCENARIO_FILTER.NOT_STARTED,
    label: "Not started",
    chipColor: "default",
  }),
  Object.freeze({
    id: LIVE_SCENARIO_FILTER.CRITICAL,
    label: "Critical",
    chipColor: "warning",
  }),
]);

export const LIVE_TRIAL_STATE_META = Object.freeze({
  [LIVE_TRIAL_STATE.QUEUED]: Object.freeze({
    statusKey: LIVE_TRIAL_STATE.QUEUED,
    label: "Queued",
    role: "neutral",
  }),
  [LIVE_TRIAL_STATE.RUNNING]: Object.freeze({
    statusKey: LIVE_TRIAL_STATE.RUNNING,
    label: "Running",
    role: "info",
  }),
  [LIVE_TRIAL_STATE.GRADING]: Object.freeze({
    statusKey: LIVE_TRIAL_STATE.GRADING,
    label: "Grading",
    role: "info",
  }),
  [LIVE_TRIAL_STATE.DONE]: Object.freeze({
    statusKey: LIVE_TRIAL_STATE.DONE,
    label: "Done",
    role: "neutral",
  }),
  [LIVE_TRIAL_STATE.INTERRUPTED]: Object.freeze({
    statusKey: LIVE_TRIAL_STATE.INTERRUPTED,
    label: "Interrupted",
    role: "warning",
  }),
  [LIVE_TRIAL_STATE.NOT_STARTED]: Object.freeze({
    statusKey: LIVE_TRIAL_STATE.NOT_STARTED,
    label: "Not started",
    role: "neutral",
  }),
});

export const LIVE_TRIAL_VERDICT_META = Object.freeze({
  [LIVE_TRIAL_VERDICT.PASSED]: Object.freeze({
    statusKey: LIVE_TRIAL_VERDICT.PASSED,
    label: "Passed",
    role: "success",
  }),
  [LIVE_TRIAL_VERDICT.FAILED]: Object.freeze({
    statusKey: LIVE_TRIAL_VERDICT.FAILED,
    label: "Failed",
    role: "danger",
  }),
  [LIVE_TRIAL_VERDICT.UNMEASURED]: Object.freeze({
    statusKey: LIVE_TRIAL_VERDICT.UNMEASURED,
    label: "Not scored",
    role: "neutral",
  }),
});

export const LIVE_SCENARIO_COPY = Object.freeze({
  columnTitle: (totalCount) => `Scenarios (${totalCount})`,
  followingLiveLabel: "Following live",
  pinnedLabel: "Pinned",
  searchPlaceholder: "Search scenarios",
  searchAriaLabel: "Search scenarios",
  searchFilteredPlaceholder: (shownCount, totalCount) =>
    `${shownCount} of ${totalCount} shown`,
  clearSearchAriaLabel: "Clear search",
  filterGroupAriaLabel: "Filter scenarios",
  listAriaLabel: "Scenario trials",
  trialIndexLabel: (trialIndex) => `Trial ${trialIndex}`,
  turnCountLabel: (turnCount) =>
    turnCount === 1 ? "1 turn" : `${turnCount} turns`,
  criticalLabel: "Critical",
  criticalTooltip:
    "Critical scenario (must pass) — tracked separately in every run.",
  backToRunningLabel: "Back to the running call",
  backToRunningDetail: (scenarioName) => `Running now: ${scenarioName}`,
  trialNotFoundNotice: "Trial not found in this run",
  selectedTrialHiddenHint: "Selected trial hidden by filters",
  showHiddenTrialLabel: "Show",
  nonAgentReasonTooltip:
    "Infrastructure or environment issue — not counted against the agent.",
  emptyRunTitle: "No scenarios in this run",
  emptyRunBody: "Trials will appear here as soon as the run starts.",
  emptyFilterTitle: "No scenarios match these filters",
  resetFiltersLabel: "Reset filters",
});

export const LIVE_SCENARIO_SKELETON_COUNT = 5;
export const LIVE_SCENARIO_VIRTUAL_OVERSCAN = 6;
export const LIVE_SCENARIO_ESTIMATED_ROW_HEIGHT = 86;
export const LIVE_SCENARIO_ESTIMATED_REASON_ROW_HEIGHT = 122;
export const LIVE_SCENARIO_INITIAL_VIEWPORT_WIDTH = 340;
export const LIVE_SCENARIO_INITIAL_VIEWPORT_HEIGHT = 720;

export function isNonAgentEndedReason(endedReason) {
  if (!endedReason || !endedReason.domain) {
    return false;
  }
  return NON_AGENT_FAILURE_DOMAINS.has(endedReason.domain);
}

/**
 * Resolves the display verdict directly from the server payload while keeping
 * execution state strictly separate from verdict. Unfinished trials always
 * return null; finished trials trust the server verdict verbatim so list
 * counts stay in exact agreement with run header counts.
 *
 * @param {Object | null | undefined} trial
 * @returns {string | null}
 */
export function resolveLiveTrialVerdict(trial) {
  if (!trial || trial.state !== LIVE_TRIAL_STATE.DONE) {
    return null;
  }
  if (
    trial.verdict === LIVE_TRIAL_VERDICT.PASSED ||
    trial.verdict === LIVE_TRIAL_VERDICT.FAILED ||
    trial.verdict === LIVE_TRIAL_VERDICT.UNMEASURED
  ) {
    return trial.verdict;
  }
  return LIVE_TRIAL_VERDICT.UNMEASURED;
}

export function matchesLiveScenarioFilter(trial, filterId) {
  if (!trial) {
    return false;
  }
  switch (filterId) {
    case LIVE_SCENARIO_FILTER.ALL:
      return true;
    case LIVE_SCENARIO_FILTER.RUNNING:
      return (
        trial.state === LIVE_TRIAL_STATE.RUNNING ||
        trial.state === LIVE_TRIAL_STATE.GRADING
      );
    case LIVE_SCENARIO_FILTER.PASSED:
      return resolveLiveTrialVerdict(trial) === LIVE_TRIAL_VERDICT.PASSED;
    case LIVE_SCENARIO_FILTER.FAILED:
      return resolveLiveTrialVerdict(trial) === LIVE_TRIAL_VERDICT.FAILED;
    case LIVE_SCENARIO_FILTER.NOT_SCORED:
      return resolveLiveTrialVerdict(trial) === LIVE_TRIAL_VERDICT.UNMEASURED;
    case LIVE_SCENARIO_FILTER.INTERRUPTED:
      return trial.state === LIVE_TRIAL_STATE.INTERRUPTED;
    case LIVE_SCENARIO_FILTER.NOT_STARTED:
      return trial.state === LIVE_TRIAL_STATE.NOT_STARTED;
    case LIVE_SCENARIO_FILTER.CRITICAL:
      return Boolean(trial.critical);
    default:
      return true;
  }
}

export function matchesLiveScenarioSearch(trial, rawQuery) {
  const normalizedQuery = String(rawQuery || "")
    .trim()
    .toLowerCase();
  if (!normalizedQuery) {
    return true;
  }
  const searchableText = [
    trial?.scenario_name,
    trial?.persona_label,
    trial?.scenario_key,
    trial?.ended_reason?.text,
  ]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
  return searchableText.includes(normalizedQuery);
}

export function countLiveScenarioFilters(trials) {
  const counts = {
    [LIVE_SCENARIO_FILTER.ALL]: 0,
    [LIVE_SCENARIO_FILTER.RUNNING]: 0,
    [LIVE_SCENARIO_FILTER.PASSED]: 0,
    [LIVE_SCENARIO_FILTER.FAILED]: 0,
    [LIVE_SCENARIO_FILTER.NOT_SCORED]: 0,
    [LIVE_SCENARIO_FILTER.INTERRUPTED]: 0,
    [LIVE_SCENARIO_FILTER.NOT_STARTED]: 0,
    [LIVE_SCENARIO_FILTER.CRITICAL]: 0,
  };

  for (const trial of trials) {
    counts[LIVE_SCENARIO_FILTER.ALL] += 1;
    if (matchesLiveScenarioFilter(trial, LIVE_SCENARIO_FILTER.RUNNING)) {
      counts[LIVE_SCENARIO_FILTER.RUNNING] += 1;
    }
    if (matchesLiveScenarioFilter(trial, LIVE_SCENARIO_FILTER.PASSED)) {
      counts[LIVE_SCENARIO_FILTER.PASSED] += 1;
    }
    if (matchesLiveScenarioFilter(trial, LIVE_SCENARIO_FILTER.FAILED)) {
      counts[LIVE_SCENARIO_FILTER.FAILED] += 1;
    }
    if (matchesLiveScenarioFilter(trial, LIVE_SCENARIO_FILTER.NOT_SCORED)) {
      counts[LIVE_SCENARIO_FILTER.NOT_SCORED] += 1;
    }
    if (matchesLiveScenarioFilter(trial, LIVE_SCENARIO_FILTER.INTERRUPTED)) {
      counts[LIVE_SCENARIO_FILTER.INTERRUPTED] += 1;
    }
    if (matchesLiveScenarioFilter(trial, LIVE_SCENARIO_FILTER.NOT_STARTED)) {
      counts[LIVE_SCENARIO_FILTER.NOT_STARTED] += 1;
    }
    if (matchesLiveScenarioFilter(trial, LIVE_SCENARIO_FILTER.CRITICAL)) {
      counts[LIVE_SCENARIO_FILTER.CRITICAL] += 1;
    }
  }

  return counts;
}
