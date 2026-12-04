export const READINESS_LINE_STATUS = Object.freeze({
  SUPPORTED: "supported",
  PARTIAL: "partial",
  BLOCKED: "blocked",
  UNAVAILABLE: "unavailable",
  UNTESTED: "untested",
  STALE: "stale",
});

export const RUN_SUBMIT_OUTCOME = Object.freeze({
  RUN_NOT_CREATED: "run_not_created",
  RUN_SUBMIT_UNCONFIRMED: "run_submit_unconfirmed",
});

export const BLOCKER_EDITABLE_FIELD = Object.freeze({
  START_COMMAND: "start_command",
  SESSION_ID: "session_id",
});

export const READINESS_CHECK_LABEL = Object.freeze({
  start: "Starts and replies",
  message: "One-turn messages",
  continuity: "Keeps context across turns",
  streaming: "Streams its replies",
  tool_discovery: "Agent's tools found",
  tool_routing: "Tools wired to the test world",
  state: "Evidence the checks need",
  audio: "Call recordings",
  files: "Files the agent writes",
  browser: "Pages the agent opens",
  children: "Sub-agents",
  hidden_material: "Answers hidden from the agent",
  reset: "World resets",
  resume: "Resumes interrupted cases",
  cancel: "Run can be stopped",
  grading: "Grading coverage",
});

// Maps run-plan readiness_lines[].check ids to ReadyToRunSection capability area ids
// so both sources integrate into one panel without duplicating rows.
export const CHECK_TO_READINESS_AREA = Object.freeze({
  start: "start_and_message",
  message: "start_and_message",
  continuity: "start_and_message",
  streaming: "start_and_message",
  tool_discovery: "tool_binding",
  tool_routing: "tool_binding",
  reset: "reset",
  resume: "reset",
  cancel: "cancellation",
  state: "evidence",
  audio: "evidence",
  files: "evidence",
  browser: "evidence",
  children: "evidence",
  hidden_material: "evidence",
  grading: "grading",
});

export const BLOCKER_TO_READINESS_AREA = Object.freeze({
  runtime_native_command_missing: "start_and_message",
  continuity_session_id_missing: "start_and_message",
  target_runtime_configuration_missing: "start_and_message",
  engine_unsupported: "start_and_message",
  runtime_unsupported: "start_and_message",
});

export const READINESS_LINE_STATUS_LABEL = Object.freeze({
  [READINESS_LINE_STATUS.SUPPORTED]: "Supported",
  [READINESS_LINE_STATUS.PARTIAL]: "Partial",
  [READINESS_LINE_STATUS.BLOCKED]: "Blocked",
  [READINESS_LINE_STATUS.UNAVAILABLE]: "Unavailable",
  [READINESS_LINE_STATUS.UNTESTED]: "Untested",
  [READINESS_LINE_STATUS.STALE]: "Stale",
});

export const READINESS_LINE_STATUS_ROLE = Object.freeze({
  [READINESS_LINE_STATUS.SUPPORTED]: "success",
  [READINESS_LINE_STATUS.PARTIAL]: "warning",
  [READINESS_LINE_STATUS.BLOCKED]: "danger",
  [READINESS_LINE_STATUS.UNAVAILABLE]: "neutral",
  [READINESS_LINE_STATUS.UNTESTED]: "neutral",
  [READINESS_LINE_STATUS.STALE]: "warning",
});

export const BLOCKER_FIELD_META = Object.freeze({
  [BLOCKER_EDITABLE_FIELD.START_COMMAND]: Object.freeze({
    title: "Starts and replies",
    label: "Start command",
    placeholder: "Start command",
    defaultValue: "",
    maxLength: 1000,
  }),
  [BLOCKER_EDITABLE_FIELD.SESSION_ID]: Object.freeze({
    title: "Keeps context across turns",
    label: "Session ID field",
    placeholder: "session_id",
    defaultValue: "session_id",
    maxLength: 255,
  }),
});

export const BLOCKER_CODE_TITLE = Object.freeze({
  runtime_native_command_missing: "Starts and replies",
  continuity_session_id_missing: "Keeps context across turns",
  target_runtime_configuration_missing: "Agent configuration",
  engine_unsupported: "Agent runtime",
  runtime_unsupported: "Agent runtime",
});

const plural = (count, singular, pluralWord) =>
  `${count} ${count === 1 ? singular : pluralWord}`;

export const formatReadinessCheckLabel = (check) =>
  READINESS_CHECK_LABEL[check] ||
  String(check || "")
    .replace(/_/g, " ")
    .replace(/^\w/, (character) => character.toUpperCase());

const escapeRegex = (value) =>
  String(value).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

export const formatReadinessDetail = (check, status, detail) => {
  const text = String(detail || "").trim();
  if (!text) return "";
  const label = formatReadinessCheckLabel(check);
  const statusLabel = READINESS_LINE_STATUS_LABEL[status] || status || "";
  if (!label || !statusLabel) return text;
  const prefixPattern = new RegExp(
    `^${escapeRegex(label)}\\s*:\\s*${escapeRegex(statusLabel)}(?:\\s*[—–\\-·.:]\\s*|\\.\\s*$)?`,
    "i",
  );
  return text.replace(prefixPattern, "").trim();
};

const formatDurationLimit = (seconds, unitSuffix) => {
  if (!Number.isFinite(seconds) || seconds <= 0) return null;
  const roundedSeconds = Math.round(seconds);
  if (roundedSeconds >= 60 && roundedSeconds % 60 === 0) {
    return `${roundedSeconds / 60} min ${unitSuffix}`;
  }
  if (roundedSeconds >= 60) {
    const minutes = Math.floor(roundedSeconds / 60);
    const remainingSeconds = roundedSeconds % 60;
    return `${minutes}m ${remainingSeconds}s ${unitSuffix}`;
  }
  return `${roundedSeconds} sec ${unitSuffix}`;
};

export const formatExecutionLimits = ({
  maxDurationSeconds = null,
  maxTurns = null,
  agentType = "voice",
} = {}) => {
  const parts = [];
  const durationSuffix = agentType === "chat" ? "a conversation" : "a call";
  const durationText = formatDurationLimit(maxDurationSeconds, durationSuffix);
  if (durationText) parts.push(durationText);
  if (Number.isFinite(maxTurns) && maxTurns > 0) {
    parts.push(plural(Math.round(maxTurns), "turn", "turns"));
  }
  return parts.length > 0 ? parts.join(" · ") : null;
};

export const LIVE_RUN_PLAN_COPY = Object.freeze({
  conversationsLabel: "Trials per scenario",
  conversationsFormula: (trials, runnableScenarios, conversations) =>
    `${trials} × ${plural(runnableScenarios, "scenario", "scenarios")} = ${plural(conversations, "conversation", "conversations")}`,
  limitsLabel: "Limits",
  readinessTitle: "Ready to run",
  readinessNoBlocker: "No blocker",
  readinessBlockers: (count) =>
    count ? `${plural(count, "blocker", "blockers")} to fix` : "No blocker",
  needsYou: "Needs you",
  needsYouHint: "Only you can change these",
  recheck: "Re-check",
  checking: "Checking…",
  saveAndRecheck: "Save and re-check",
  savingAndRechecking: "Saving…",
  singleFieldNote:
    "Only this value changes; everything else on the agent keeps its value. Saving checks the pair again.",
  blockerSaveError: "Couldn't save that value. Try again.",
  blockerFallbackTitle: "Blocker",
  blockerGrid: Object.freeze({
    saw: "What we saw",
    fix: "Fix",
  }),
  submitNotCreatedDefault:
    "No run created: the scheduler is unavailable. Nothing was charged.",
  submitNotCreatedPrefix: "No run created",
  submitNotCreatedNoCharge: "Nothing was charged.",
  tryAgain: "Try again",
  submitUnconfirmedMessage:
    "Couldn't confirm the run started. Find it before starting again.",
  submitUnconfirmedBlocked:
    "An earlier run submission hasn't been confirmed yet. Find it before starting another run.",
  findSubmittedRun: "Find submitted run",
  findingSubmittedRun: "Finding…",
  submittedRunNotFound:
    "No run found for that submission yet. Check Runs or try again.",
  submittedRunLookupError: "Couldn't check for the submitted run. Try again.",
  openRuns: "Open Runs",
  noAgentTitle: "Not ready to run · Connect an agent on Overview",
  noAgentBody:
    "This environment has no connected agent yet. Connect an agent on Overview before opening a run.",
  openOverview: "Open Overview",
});
