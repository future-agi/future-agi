import { v4 as uuidv4 } from "uuid";

/*
  What a failed check or launch of an ask means for the next step, and the key
  that makes a launch sent again return the ask it started. No React and no
  request of their own.

  The keys and the runs with a launch in doubt are kept in the tab's session,
  so a reload (or a duplicated tab) still holds them. A tab opened on its own
  starts with none.
*/

const STORE = "futureagi.simulate.askLaunches";
// Where the session can't be written (storage off or full), the page keeps
// them, and is read until a write succeeds again: the session's copy is then
// behind the page's.
let inPage = { keys: {}, unanswered: {} };
let stored = true;
const listeners = new Set();

function read() {
  if (!stored) return inPage;
  try {
    const kept = JSON.parse(window.sessionStorage.getItem(STORE) || "null");
    if (kept?.keys && kept?.unanswered) return kept;
    return { keys: {}, unanswered: {} };
  } catch {
    return inPage;
  }
}

function write(next, { notify = false } = {}) {
  inPage = next;
  try {
    window.sessionStorage.setItem(STORE, JSON.stringify(next));
    stored = true;
  } catch {
    // The page's copy stands in until a write succeeds.
    stored = false;
  }
  if (notify) listeners.forEach((listener) => listener());
}

// One key per run and request, kept until a launch of it is answered. A launch
// whose answer was lost may have started an ask; the same request sent again,
// from this composer, one opened later, or after a reload, carries the same
// key, and the server returns the ask it started instead of starting (and
// charging for) another.
const slotOf = (executionId, bodyKey) => `${executionId}\n${bodyKey}`;

/** The key a launch of this request on this run carries. */
export function launchKeyOf(executionId, bodyKey) {
  const store = read();
  const slot = slotOf(executionId, bodyKey);
  if (!store.keys[slot]) {
    store.keys[slot] = uuidv4();
    write(store);
  }
  return store.keys[slot];
}

/** Done with this key: the next launch of the request is a new ask. */
export function forgetLaunchKey(executionId, bodyKey) {
  const store = read();
  delete store.keys[slotOf(executionId, bodyKey)];
  write(store);
}

// Runs where a launch got no answer: until one of their launches is answered,
// or the ask it started is listed, each composer on the run says an earlier
// launch may have started. An edit is another request with its own key, so
// only this warning covers it. Each holds the asks listed when it was lost
// (null until the tab notes them).

/** A launch on this run got no answer: it may have started an ask. */
export function markUnanswered(executionId) {
  const store = read();
  // The list is noted again for this launch.
  store.unanswered[executionId] = null;
  write(store, { notify: true });
}

/** A launch on this run was answered: the person is shown where it went. */
export function markAnswered(executionId) {
  const store = read();
  delete store.unanswered[executionId];
  write(store, { notify: true });
}

/** Whether a launch on this run got no answer and none is settled since. */
export const unansweredOn = (executionId) => executionId in read().unanswered;

/** The asks the run listed when its launch got no answer. */
export function noteListed(executionId, askIds) {
  const store = read();
  if (store.unanswered[executionId] !== null) return;
  store.unanswered[executionId] = [...askIds];
  write(store);
}

/**
 * Once the run lists, newest first, an ask ahead of those it listed when the
 * launch was lost, that launch started it: its keys and the doubt are dropped.
 * Asks behind them are older (a page loaded with Show older) and settle
 * nothing. Returns the settled ask's id, or null.
 */
export function settleListed(executionId, askIds) {
  const store = read();
  const seen = store.unanswered[executionId];
  if (!Array.isArray(seen)) return null;
  const firstSeen = askIds.findIndex((id) => seen.includes(id));
  // None of the noted asks listed: nothing says which ask is newer.
  const newer = !seen.length ? askIds : askIds.slice(0, Math.max(firstSeen, 0));
  if (!newer.length) return null;
  delete store.unanswered[executionId];
  Object.keys(store.keys)
    .filter((slot) => slot.startsWith(`${executionId}\n`))
    .forEach((slot) => delete store.keys[slot]);
  write(store, { notify: true });
  // The oldest of them came closest after the launch.
  return newer[newer.length - 1];
}

/** For useSyncExternalStore: told when a run's doubt changes. */
export function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

// Refusal codes that say to try again in a moment, however they arrive: as a
// refused check or launch, or as the check's own refusal.
const TRANSIENT = new Set([
  "evidence_unavailable",
  "credit_check_unavailable",
  "not_finished",
]);

/** A refusal that may pass sent again unchanged. */
export const isTransientCode = (code) => TRANSIENT.has(code);

/** No answer came back, or the server failed: the launch may have started. */
export const mayHaveStarted = (failure) => {
  const status = failure?.statusCode;
  return !status || status >= 500;
};

/**
 * A failure that may pass if sent again unchanged: no answer, a server
 * failure, too many requests, or a transient refusal. Any other refusal says
 * why, and would fail the same way until something changes.
 */
export const isRetryable = (failure) =>
  mayHaveStarted(failure) ||
  failure?.statusCode === 429 ||
  isTransientCode(failure?.code);
