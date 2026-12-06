// A batch submit carries an Idempotency-Key: the server returns the first batch
// to a resubmit with the same key, so a submission whose outcome is unknown can
// be retried with that key without the batch running, or being charged, twice.

export const BATCH_OUTCOME_UNKNOWN = "outcome_unknown";

export const BATCH_OUTCOME_UNKNOWN_MESSAGE =
  "We could not confirm the batch was accepted. Retrying is safe.";

// How long after a key is made a retry with it is known to be safe. The
// gateway remembers a key while it keeps the key's batch: without Redis until
// one hour after the batch completes (which can be soon after the submit),
// with Redis until 24 hours after the batch was created. The browser knows
// neither the mode nor the completion time, so it uses the bound that holds in
// both: one hour from the key's creation.
export const BATCH_SAFE_RETRY_WINDOW_MS = 60 * 60 * 1000;

export const isBatchKeyPastSafeRetry = (createdAt, now = Date.now()) =>
  Number.isFinite(createdAt) && now - createdAt > BATCH_SAFE_RETRY_WINDOW_MS;

export const BATCH_OUTCOME_UNKNOWN_EXPIRED_MESSAGE =
  "We could not confirm the batch was accepted, and the earlier attempt may have run. " +
  "The gateway may no longer recognise this submission, so a retry may run the batch again.";

export const BATCH_NEW_KEY_CONFIRM_MESSAGE =
  "This sends the requests as a new batch. If the earlier attempt ran, the batch runs, and is charged, again.";

// The Discard button's own text: it is what the user acts on, so it says the
// earlier attempt may have run, not only the note above it.
export const BATCH_DISCARD_LABEL = "Discard (the earlier attempt may have run)";

// The Batch Jobs list cannot be relied on here: it shows only batches whose id
// this page received since it was opened, and an attempt with an unknown
// outcome may have no id at all, so the note does not send the user there.
export const BATCH_DISCARD_HINT =
  "Discard ends this submission so the requests can be edited. The earlier attempt may have run, or may still run, even if it never appears in the Batch Jobs list: submitting the same requests again may run them twice.";

export const isBatchOutcomeUnknown = (result) =>
  result?.status === BATCH_OUTCOME_UNKNOWN;

// No answer at all (a timeout, a dropped connection), a timeout status, or a
// server or proxy error: the submission may have been accepted. Any other
// status is a definite answer.
export const isBatchSubmitErrorOutcomeUnknown = (error) => {
  const status = Number(error?.statusCode);
  if (!Number.isFinite(status) || status <= 0) return true;
  return status === 408 || status >= 500;
};

// `crypto.randomUUID` is not available in every browser/webview context; a
// missing one must not stop the submission.
export const newBatchIdempotencyKey = () => {
  const randomUUID = globalThis.crypto?.randomUUID;
  if (typeof randomUUID === "function") {
    return randomUUID.call(globalThis.crypto);
  }
  return `batch-${Date.now().toString(36)}-${Math.random()
    .toString(36)
    .slice(2)}`;
};
