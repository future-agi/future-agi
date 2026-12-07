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
export const canRetry = (v, now = Date.now()) =>
  (v.check === "failed" && v.checkFailure?.retryable !== false) ||
  isStalled(v, now);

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

export const isReadingFailure = (failure) =>
  Boolean(failure?.code && Object.hasOwn(FAILURE_TEXT, failure.code));

export const failureText = (failure) => {
  if (!failure) return "";
  return FAILURE_TEXT[failure.code] || failure.message || failure.code;
};
