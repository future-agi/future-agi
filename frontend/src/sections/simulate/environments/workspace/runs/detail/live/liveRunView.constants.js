import {
  LIVE_EVAL_STATUS,
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";

export { LIVE_EVAL_STATUS };
import {
  LIVE_AGENT_CONNECTOR,
  LIVE_STAGE_TYPE,
} from "./stageRegistry.constants";

export const STALLED_HEARTBEAT_THRESHOLD_SECONDS = 15;
export const LIVE_CLOCK_TICK_INTERVAL_MS = 1000;

export const STOPPABLE_LIVE_RUN_STATUSES = new Set([
  LIVE_RUN_STATUS.QUEUED,
  LIVE_RUN_STATUS.RUNNING,
]);

export const ACTIVE_LIVE_TRIAL_STATES = new Set([
  LIVE_TRIAL_STATE.QUEUED,
  LIVE_TRIAL_STATE.RUNNING,
  LIVE_TRIAL_STATE.GRADING,
]);

export const LIVE_SUBGOAL_RESULT = Object.freeze({
  PASSED: "passed",
  FAILED: "failed",
  NOT_APPLICABLE: "not_applicable",
  INCONCLUSIVE: "inconclusive",
  UNMEASURED: "unmeasured",
  PENDING: "pending",
});

export const LIVE_EVAL_KIND = Object.freeze({
  METRIC: "metric",
  CHECKPOINT: "checkpoint",
  EVALUATION: "evaluation",
});

export const LIVE_EVAL_KIND_ICON = Object.freeze({
  [LIVE_EVAL_KIND.METRIC]: "solar:chart-square-linear",
  [LIVE_EVAL_KIND.CHECKPOINT]: "solar:checklist-minimalistic-linear",
  [LIVE_EVAL_KIND.EVALUATION]: "solar:shield-check-linear",
});

export const PROVIDER_DISPLAY_NAME = Object.freeze({
  [LIVE_AGENT_CONNECTOR.VAPI]: "Vapi",
  [LIVE_AGENT_CONNECTOR.RETELL]: "Retell",
  [LIVE_AGENT_CONNECTOR.RETELL_CHAT]: "Retell",
  [LIVE_AGENT_CONNECTOR.LIVEKIT]: "LiveKit",
  [LIVE_AGENT_CONNECTOR.PHONE]: "Phone",
  [LIVE_AGENT_CONNECTOR.GITHUB]: "GitHub",
  [LIVE_AGENT_CONNECTOR.ARCHIVE]: "Archive",
  [LIVE_AGENT_CONNECTOR.REMOTE]: "Remote endpoint",
  [LIVE_AGENT_CONNECTOR.HOSTED_AGENT]: "Hosted agent",
  [LIVE_AGENT_CONNECTOR.MCP_CLIENT]: "MCP",
  [LIVE_AGENT_CONNECTOR.AUTO]: "Auto",
});

export function formatProviderName(rawProvider) {
  if (typeof rawProvider !== "string") return "Provider";
  const trimmed = rawProvider.trim();
  if (!trimmed) return "Provider";
  const normalized = trimmed.toLowerCase();
  if (Object.prototype.hasOwnProperty.call(PROVIDER_DISPLAY_NAME, normalized)) {
    return PROVIDER_DISPLAY_NAME[normalized];
  }
  return trimmed.charAt(0).toUpperCase() + trimmed.slice(1);
}

export function formatTrialAttemptLabel(trialIndex, attemptNumber) {
  if (trialIndex == null) return null;
  if (
    typeof attemptNumber === "number" &&
    Number.isFinite(attemptNumber) &&
    attemptNumber > 1
  ) {
    return `Trial ${trialIndex} · attempt ${Math.floor(attemptNumber)}`;
  }
  return `Trial ${trialIndex}`;
}

export function formatAgentSummary(agent) {
  if (!agent) return null;
  const source = agent.provider || agent.connector;
  const label = source ? formatProviderName(source) : null;
  const parts = [label, agent.multi_agent ? "multi-agent" : null].filter(
    Boolean,
  );
  return parts.length > 0 ? parts.join(" · ") : null;
}

export const LIVE_RUN_COPY = Object.freeze({
  header: Object.freeze({
    backAriaLabel: "Back",
    copyRunIdTooltip: "Copy run ID",
    copyRunIdAriaLabel: "Copy run ID",
    copyRunIdSuccess: "Run ID copied",
    copyRunIdError: "Couldn't copy run ID",
    stopRunLabel: "Stop run",
    finishingChipLabel: "Finishing",
    pausedChipLabel: "Paused",
    interruptedChipLabel: "Interrupted",
    runTitle: (ordinal) => (ordinal != null ? `Run ${ordinal}` : "Live run"),
    doneSummary: (done, total) => `${done}/${total} done`,
    passedLabel: "passed",
    failedLabel: "failed",
    notScoredSummary: (count) => `${count} not scored`,
    environmentVersion: (label) => `environment ${label}`,
    suiteVersion: (label) => `suite ${label}`,
    agentVersion: (label) => `agent ${label}`,
    outcomeBarAriaLabel: ({
      done,
      total,
      passed,
      failed,
      not_scored: notScored,
      remaining,
    }) =>
      `${done} of ${total} done: ${passed} passed, ${failed} failed, ${notScored} not scored, ${remaining} remaining`,
  }),
  critical: Object.freeze({
    heading: "Critical scenarios",
    passedOfTotal: (passed, total) => `${passed} of ${total}`,
    passedSuffix: "passed",
    failedSummary: (failed) => `${failed} failed`,
    tooltip: "Scenarios marked critical, counted as they settle.",
  }),
  banners: Object.freeze({
    stalledLine: (seconds) =>
      `No heartbeat for ${seconds}s — the run may be stalled`,
    providerPauseLine: ({ provider, statusCode, retryAfterSeconds }) =>
      `Paused — ${provider} returned ${statusCode} (rate limited). Retrying in ${retryAfterSeconds} s; queued calls hold. Not counted against the agent.`,
  }),
  columns: Object.freeze({
    scenariosTitle: (total) => `Scenarios (${total})`,
    noScenarios: "Waiting for scenarios to start.",
    selectScenarioPrompt: "Select a scenario to inspect its live progress.",
    loadingLiveRun: "Loading live run…",
    turnsCount: (count) => (count === 1 ? "1 turn" : `${count} turns`),
    repeatLabel: (trialIndex) => `repeat ${trialIndex}`,
    criticalAriaLabel: "Critical scenario",
  }),
  trialStateLabel: Object.freeze({
    [LIVE_TRIAL_STATE.QUEUED]: "Queued",
    [LIVE_TRIAL_STATE.RUNNING]: "Running",
    [LIVE_TRIAL_STATE.GRADING]: "Grading",
    [LIVE_TRIAL_STATE.DONE]: "Done",
    [LIVE_TRIAL_STATE.INTERRUPTED]: "Interrupted",
    [LIVE_TRIAL_STATE.NOT_STARTED]: "Not started",
  }),
  trialVerdictLabel: Object.freeze({
    [LIVE_TRIAL_VERDICT.PASSED]: "Passed",
    [LIVE_TRIAL_VERDICT.FAILED]: "Failed",
    [LIVE_TRIAL_VERDICT.UNMEASURED]: "Unmeasured",
  }),
  rightPane: Object.freeze({
    subgoalsTitle: (passedCount, totalCount) =>
      totalCount > 0
        ? `Sub-goals · ${passedCount} of ${totalCount}`
        : "Sub-goals",
    subgoalsPending: "Sub-goals update as the scenario progresses.",
    subgoalsEmpty: "No sub-goals configured for this scenario.",
    subgoalPassed: "passed",
    subgoalFailed: "missed",
    subgoalPending: "in progress",
    subgoalGrading: "Grading…",
    subgoalQueued: "—",
    subgoalNotApplicable: "not applicable",
    subgoalInconclusive: "inconclusive",
    subgoalUnmeasured: "not measured",
    evalsTitle: "Evals",
    evalsPending: "Evaluations score once the scenario finishes.",
    evalsEmpty: "No evals applied",
    loadingAriaLabel: "Loading scenario evidence",
    errorTitle: "Couldn't load scenario evidence",
    errorBody:
      "Sub-goals and evaluations could not be loaded for this scenario.",
    retryLabel: "Retry",
    retryingLabel: "Retrying…",
    evalAfterStage: Object.freeze({
      [LIVE_STAGE_TYPE.CALL]: "After the call",
      [LIVE_STAGE_TYPE.CHAT]: "After the conversation",
      [LIVE_STAGE_TYPE.TOOL_LOG]: "After the trial",
    }),
    evalAfterDefault: "After the trial",
    evalScoring: "Scoring…",
    evalQueued: "—",
    evalPassed: "Passed",
    evalFailed: "Failed",
    evalTimedOut: "Timed out",
    evalError: "Error",
    evalSkipped: "Skipped",
    evalRequiredTag: "Required",
    criticalLabel: "Critical",
    criticalNote: "Reported separately in every run.",
    endedReasonHeading: "Ended reason",
  }),
});
