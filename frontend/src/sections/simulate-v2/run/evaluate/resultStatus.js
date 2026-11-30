/*
  The status a saved result shows, in the vocabulary of the shared StatusDot.
  Neutral "completed" even when answers are mixed; only a result where every
  trial failed to grade is failed. "Stopped" is the person's Stop; "Interrupted"
  is a result the system cut off.
*/
export function resultStatusOf({ status, read, errors }) {
  if (status === "stopped") return "stopped";
  if (status === "interrupted") return "interrupted";
  if (read > 0 && errors >= read) return "failed";
  return "completed";
}

export const RESULT_STATUS_LABEL = {
  stopped: "Stopped",
  interrupted: "Interrupted",
  failed: "Failed",
  completed: "Completed",
};

export const DOCS_HREF =
  "https://docs.futureagi.com/docs/observe/features/instant-eval";
