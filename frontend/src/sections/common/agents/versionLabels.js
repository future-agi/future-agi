// How a version came to be, from its side row's trigger.
export const ORIGIN_LABEL = {
  connect: "Connected",
  creation: "Built with an environment",
  sync: "Synced",
  push: "Pushed",
  upload: "Uploaded",
  prompt: "Prompt edited",
  agent_payload: "Settings changed",
  credentials: "Credentials changed",
  skills: "Skills changed",
  provider_sync: "Provider synced",
  backfill: "Recorded",
};

// The check a new version goes through before it can run; a version from
// before versioning has none and reads as checked.
export const CHECK_LABEL = {
  pending: "Checking",
  failed: "Check failed",
  discarded: "Discarded",
};

// Where a pending check stands, when the version says.
export const STEP_LABEL = {
  snapshot: "Storing the code of",
  reading: "Reading",
  check: "Checking",
};

export const checkLabel = (v) => {
  if (v.check === "pending" && v.checkStep === "reading") return "Reading";
  if (v.check === "pending" && v.checkStep === "snapshot")
    return "Storing code";
  if (v.checkFailure?.code === "superseded") return "Superseded";
  return CHECK_LABEL[v.check] ?? null;
};

export const environmentsLabel = (count, check) => {
  if (!count) return null;
  const noun = `environment${count === 1 ? "" : "s"}`;
  return check === "failed"
    ? `Linked to ${count} ${noun}`
    : `Running in ${count} ${noun}`;
};

// Whether a checked version may be made production, retried or discarded.
export const canPromote = (v) =>
  !v.isActive && !["pending", "failed", "discarded"].includes(v.check);
export const CHECK_WAIT_LIMIT_MS = 60 * 60 * 1000;
export const isStalled = (v, now = Date.now()) => {
  if (v.check !== "pending") return false;
  const started = Math.max(
    0,
    ...[v.createdAt, v.checkStartedAt]
      .filter(Boolean)
      .map((at) => new Date(at).getTime())
      .filter(Number.isFinite),
  );
  return started > 0 && now - started >= CHECK_WAIT_LIMIT_MS;
};
// Reading failures that are marked non-retryable for automatic Temporal retries
// (so the platform doesn't automatically burn another call budget), while still
// allowing a user to trigger a manual Retry read from the UI.
const MANUAL_RETRY_READING_CODES = new Set([
  "agent_reading_call_limit",
  "agent_reading_timed_out",
  "agent_reading_incomplete",
  "agent_reading_model_error",
  "agent_reading_crashed",
  "agent_reading_invalid",
  "agent_reading_unavailable",
]);

export const canRetryFailure = (failure) =>
  !failure ||
  failure.retryable !== false ||
  Boolean(failure.code && MANUAL_RETRY_READING_CODES.has(failure.code));

export const canRetry = (v, now = Date.now()) =>
  (v.check === "failed" && canRetryFailure(v.checkFailure)) ||
  isStalled(v, now) ||
  (v.check === "passed" && Boolean(v.canSettleConnector));

export const missingCredentials = (failure) =>
  failure?.code === "credentials_missing" ? failure.missing ?? [] : [];
export const canDiscard = (v) =>
  !v.isActive && ["pending", "failed"].includes(v.check);

// What a failed reading means, in the page's words.
export const FAILURE_TEXT = {
  agent_type_unsupported:
    "This kind of agent isn't supported yet (browser, computer-use and crawler agents).",
  subfolder_not_found: "The folder named isn't in the repository.",
  channel_changed:
    "This version changed from chat to voice or back; connect it as a new agent.",
  agent_reading_call_limit:
    "Reading this agent took too many steps and was stopped before anything was saved.",
  agent_reading_unavailable: "The reading couldn't run. Try again in a moment.",
  agent_reading_timed_out: "Reading the agent took too long and was stopped.",
  agent_reading_crashed: "Reading the agent stopped before it finished.",
  agent_reading_invalid: "Reading the agent stopped before it finished.",
  agent_reading_model_error: "The model reading the agent returned an error.",
  agent_reading_incomplete: "The reading ended without describing the agent.",
  agent_reading_too_large: "The agent's description is too large to store.",
  agent_document_invalid:
    "The agent's description couldn't be built from what was read.",
  reading_source_empty:
    "The agent's code hadn't arrived yet, so there was nothing to read.",
  reading_job_invalid:
    "The reading couldn't start because of a problem on our side.",
  reading_output_not_empty:
    "The reading couldn't start because of a problem on our side.",
};

export const noCodeChangesLabel = (from) =>
  Number.isInteger(from) ? `No code changes from v${from}` : null;

export const isReadingFailure = (failure) =>
  Boolean(failure?.code && Object.hasOwn(FAILURE_TEXT, failure.code));

const PROVIDER_FAILURE_TEXT = {
  provider_busy:
    "The model provider is busy right now. Try Retry read in a few minutes.",
  provider_refused:
    "The model provider refused the request, which is often a temporary limit. Try Retry read in a few minutes. If it keeps failing, check the model key.",
  gateway_denied:
    "The gateway key is not allowed for this model. Retrying won't help until the gateway key permissions are updated.",
};

const modelErrorText = (failure) =>
  PROVIDER_FAILURE_TEXT[failure.providerFailure] ||
  (failure.retryable === false
    ? FAILURE_TEXT.agent_reading_model_error
    : `${FAILURE_TEXT.agent_reading_model_error} Try Retry read.`);

export const CHECK_FAILED_FALLBACK =
  "Check failed without returning a detail. Try Retry to check again.";

export const failureText = (failure) => {
  if (!failure) return "";
  if (failure.code === "agent_reading_model_error") {
    return modelErrorText(failure);
  }
  const base = FAILURE_TEXT[failure.code] || failure.message || failure.code;
  if (
    failure.code === "agent_reading_call_limit" &&
    Number.isInteger(failure.calls) &&
    failure.calls > 0 &&
    Number.isInteger(failure.limit) &&
    failure.limit > 0
  ) {
    return `${base} (${failure.calls}/${failure.limit} model calls)`;
  }
  return base;
};
