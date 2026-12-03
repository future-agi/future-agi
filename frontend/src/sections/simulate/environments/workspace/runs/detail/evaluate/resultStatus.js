/*
  The status a saved result shows. A mixed answer set is neither a pass nor a
  fail, so a finished ask reads a grey "Completed"; only one where every trial
  read came back a grading error reads "Failed". "Stopped" is the person's
  Stop; "Interrupted" is an ask the system cut off.

  The ask API has three statuses: running, finished and stopped (with a
  stop_cause). Stop records the cause "person"; any other cause (credits ran
  out, usage denied) is the system's. When the system cuts an ask off it
  closes the unread rows with one of the causes below and stops the ask on
  that cause; a row carrying one marks the ask as cut off even if only the
  rows are read. A row whose worker was lost ("worker_died") is that row's
  error, not a cut-off.
*/
export const RESULT_STATUS = {
  ANSWERING: "running",
  COMPLETED: "completed",
  FAILED: "failed",
  STOPPED: "stopped",
  INTERRUPTED: "interrupted",
};

export const RESULT_STATUS_LABEL = {
  running: "Answering",
  completed: "Completed",
  failed: "Failed",
  stopped: "Stopped",
  interrupted: "Interrupted",
};

export const PERSON_STOP_CAUSE = "person";

// The causes the backend gives rows it closed unread when it cut the ask
// off: the job ended, the queue refused it, or the job's time ran out.
export const CUT_OFF_CAUSES = new Set([
  "job_ended",
  "queue_refused",
  "not_run",
]);

/** Whether any of an ask's rows was closed by the system cutting it off. */
export const cutOffOf = (rows = []) =>
  rows.some((row) => CUT_OFF_CAUSES.has(row?.cause));

/**
 * One of RESULT_STATUS for an ask (a list summary or a detail). `read` and
 * `errors` are the trials read and how many of them came back a grading error,
 * for the question shown.
 */
export function resultStatusOf(ask, { read = 0, errors = 0, cutOff } = {}) {
  if (!ask) return null;
  if (ask.status === "running") return RESULT_STATUS.ANSWERING;
  if (ask.status === "stopped")
    return ask.stop_cause === PERSON_STOP_CAUSE
      ? RESULT_STATUS.STOPPED
      : RESULT_STATUS.INTERRUPTED;
  if (ask.status === "interrupted") return RESULT_STATUS.INTERRUPTED;
  if (cutOff ?? cutOffOf(ask.results)) return RESULT_STATUS.INTERRUPTED;
  if (read > 0 && errors >= read) return RESULT_STATUS.FAILED;
  return RESULT_STATUS.COMPLETED;
}

/**
 * How the status dot is drawn: the shared status map's key and role. Running
 * pulses blue; every settled state is a grey dot (Interrupted included,
 * which the shared map would otherwise colour as a warning), Failed red.
 */
export function statusDotOf(status) {
  if (status === RESULT_STATUS.ANSWERING)
    return { status: "running", role: "info" };
  if (status === RESULT_STATUS.FAILED)
    return { status: "failed", role: "danger" };
  return { status: status || "completed", role: "neutral" };
}

// The guide for this tab.
export const DOCS_HREF =
  "https://docs.futureagi.com/docs/environments/guides/ask-about-a-run";
