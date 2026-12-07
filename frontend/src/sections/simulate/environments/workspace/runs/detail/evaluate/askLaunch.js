import { v4 as uuidv4 } from "uuid";

/*
  What a failed check or launch of an ask means for the next step, and the key
  that makes a launch sent again return the ask it started. No React and no
  request of their own.
*/

// One key per run and request, kept until a launch of it is answered. A launch
// whose answer was lost may have started an ask; the same request sent again,
// from this composer or one opened later, carries the same key, and the server
// returns the ask it started instead of starting (and charging for) another.
const keys = new Map();
const slotOf = (executionId, bodyKey) => `${executionId}\n${bodyKey}`;

/** The key a launch of this request on this run carries. */
export function launchKeyOf(executionId, bodyKey) {
  const slot = slotOf(executionId, bodyKey);
  if (!keys.has(slot)) keys.set(slot, uuidv4());
  return keys.get(slot);
}

/** Done with this key: the next launch of the request is a new ask. */
export function forgetLaunchKey(executionId, bodyKey) {
  keys.delete(slotOf(executionId, bodyKey));
}

// Runs where a launch got no answer: until one of their launches is answered,
// each composer on the run says an earlier launch may have started. An edit is
// another request with its own key, so only this warning covers it.
const unanswered = new Set();

/** A launch on this run got no answer: it may have started an ask. */
export const markUnanswered = (executionId) => unanswered.add(executionId);

/** A launch on this run was answered: the person is shown where it went. */
export const markAnswered = (executionId) => unanswered.delete(executionId);

/** Whether a launch on this run got no answer and none has been answered since. */
export const unansweredOn = (executionId) => unanswered.has(executionId);

/** No answer came back, or the server failed: the launch may have started. */
export const mayHaveStarted = (failure) => {
  const status = failure?.statusCode;
  return !status || status >= 500;
};

/**
 * A failure that may pass if sent again unchanged: no answer, a server failure,
 * too many requests, or parts of the trials not readable yet. Any other refusal
 * says why, and would fail the same way until something changes.
 */
export const isRetryable = (failure) => {
  const status = failure?.statusCode;
  return (
    !status ||
    status === 429 ||
    status >= 500 ||
    failure?.code === "evidence_unavailable"
  );
};
