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

// What a request asks, as the run's list shows an ask: the trials it reads,
// and each question's text, or each evaluation's name and mapping.
const requestOf = (kind, note, questions) =>
  JSON.stringify([kind || "", note || "", questions]);
const mappingOf = (mapping) => Object.entries(mapping || {}).sort();

/** The request a launch sends, as its listed ask would show it. */
export const requestOfBody = (body) =>
  requestOf(
    body?.selection?.kind,
    body?.selection?.note,
    (body?.questions || []).map((one) =>
      one.configured_eval
        ? ["evaluation", one.configured_eval.name, mappingOf(one.mapping)]
        : ["question", String(one.question ?? "").trim()],
    ),
  );

/** The request a listed ask was launched with. */
export const requestOfAsk = (ask) =>
  requestOf(
    ask?.selection_kind,
    ask?.note,
    (ask?.questions || []).map((one) =>
      one.configured_eval
        ? ["evaluation", one.name, mappingOf(one.configured_eval.mapping)]
        : ["question", one.name],
    ),
  );

const requestOfKey = (bodyKey) => {
  try {
    return requestOfBody(JSON.parse(bodyKey));
  } catch {
    return null;
  }
};

// Runs where a launch got no answer: until one of their launches is answered,
// or the ask it started is listed, each composer on the run says an earlier
// launch may have started. An edit is another request with its own key, so
// only this warning covers it. Each holds the requests lost, and the asks
// listed when the last was lost (null until the tab notes them).
const doubtOf = (store, executionId) => {
  const doubt = store.unanswered[executionId];
  // Kept by an earlier version of this page: it names no request, so nothing
  // listed settles it.
  if (!doubt || Array.isArray(doubt))
    return { seen: doubt || null, requests: [] };
  return doubt;
};

/** A launch of this request on this run got no answer: it may have started an ask. */
export function markUnanswered(executionId, bodyKey) {
  const store = read();
  const { requests } = doubtOf(store, executionId);
  const request = bodyKey === undefined ? null : requestOfKey(bodyKey);
  store.unanswered[executionId] = {
    // The list is noted again for this launch.
    seen: null,
    requests:
      request && !requests.includes(request)
        ? [...requests, request]
        : requests,
  };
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
  if (!(executionId in store.unanswered)) return;
  const doubt = doubtOf(store, executionId);
  if (doubt.seen !== null) return;
  store.unanswered[executionId] = { ...doubt, seen: [...askIds] };
  write(store);
}

/**
 * Once the run lists, newest first, an ask of a lost request ahead of those it
 * listed when the launch was lost, that launch started it: the request's keys
 * are dropped, and the doubt once no lost request is left. Asks behind them
 * are older (a page loaded with Show older), and another request's ask (such
 * as another person's) is not this launch's: they settle nothing. Takes
 * `[askId, requestOfAsk(ask)]` pairs; returns the settled ask's id, or null.
 */
export function settleListed(executionId, listed) {
  const store = read();
  if (!(executionId in store.unanswered)) return null;
  const doubt = doubtOf(store, executionId);
  const { seen } = doubt;
  if (seen === null) return null;
  const firstSeen = listed.findIndex(([id]) => seen.includes(id));
  // None of the noted asks listed: nothing says which ask is newer.
  const newer = !seen.length ? listed : listed.slice(0, Math.max(firstSeen, 0));
  // The oldest of them came closest after the launch.
  const settled = newer
    .filter(([, request]) => doubt.requests.includes(request))
    .pop();
  if (!settled) return null;
  const [askId, request] = settled;
  const requests = doubt.requests.filter((one) => one !== request);
  if (requests.length) store.unanswered[executionId] = { ...doubt, requests };
  else delete store.unanswered[executionId];
  Object.keys(store.keys)
    .filter(
      (slot) =>
        slot.startsWith(`${executionId}\n`) &&
        requestOfKey(slot.slice(executionId.length + 1)) === request,
    )
    .forEach((slot) => delete store.keys[slot]);
  write(store, { notify: true });
  return askId;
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
