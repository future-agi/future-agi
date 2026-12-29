// A deployment's access token is shown once, in the reply that minted it (a
// first deploy or a rotation). This page keeps it in a module closure, keyed
// by deployment id, so it can be copied and handed to Studio while this tab is
// open. It is never written to storage, a query cache, a URL path or a log;
// a reload forgets it, so until it has been copied the browser asks before the
// page goes away.
//
// It belongs to the person who made it, in the organization they made it in,
// and to nobody else: every read names who is asking (useAccessToken.js) and
// gets nothing for anyone else. It leaves this tab as soon as that person is
// signed out or somebody else signs in, in this tab or another one, whether or
// not the page reloads.

import { isBusy } from "./format";

/** What the sign-in code keeps in localStorage, the same in every tab. */
export const SIGNED_IN_KEYS = Object.freeze({
  session: "accessToken",
  account: "fai_auth_account_id",
  // Written by a company sign-in, which ends the session of every other tab.
  generation: "fai_auth_generation",
});

const held = new Map();
const listeners = new Set();
// Bumped on sign-out. A reply that left before sign-out and arrives after it
// belongs to the previous session: its token is dropped, never held.
let sessionEpoch = 0;

const known = (value) =>
  value === undefined || value === null || value === "" ? null : String(value);

/** Whether `userId` is the person signed in to this browser right now. */
function isSignedIn(userId) {
  try {
    if (!localStorage.getItem(SIGNED_IN_KEYS.session)) return false;
    const account = known(localStorage.getItem(SIGNED_IN_KEYS.account));
    return account === null || account === userId;
  } catch {
    // No storage to ask: the reads below still check the person.
    return true;
  }
}

const allOwnersSignedIn = () =>
  [...held.values()].every((entry) => isSignedIn(entry.userId));

const askBeforeLeaving = (event) => {
  // Signing out loads the sign-in page. Nothing is worth asking about then:
  // the token goes, and with it this question.
  if (!allOwnersSignedIn()) {
    forgetAllAccessTokens();
    return;
  }
  event.preventDefault();
  // Chromium shows its question only for a set returnValue.
  event.returnValue = "";
};

/** Another tab signed out, or somebody else signed in there. */
const onSignInChange = (event) => {
  const { session, generation } = SIGNED_IN_KEYS;
  const ended =
    event.key === generation || (event.key === session && !event.newValue);
  if (ended || !allOwnersSignedIn()) forgetAllAccessTokens();
};

let watching = false;
let asking = false;

function guard() {
  if (typeof window === "undefined") return;
  const holding = held.size > 0;
  if (holding !== watching) {
    watching = holding;
    // Capture: before the listener that sends a signed-out tab away.
    if (watching) window.addEventListener("storage", onSignInChange, true);
    else window.removeEventListener("storage", onSignInChange, true);
  }
  // Nobody loses anything with a token that no longer works.
  const unsaved = [...held.values()].some(
    (entry) => !entry.saved && !entry.replaced,
  );
  if (unsaved === asking) return;
  asking = unsaved;
  if (unsaved) window.addEventListener("beforeunload", askBeforeLeaving);
  else window.removeEventListener("beforeunload", askBeforeLeaving);
}

const notify = () => {
  guard();
  listeners.forEach((listener) => listener());
};

/** Entries are replaced, never changed, so a hook sees that one is new. */
function change(id, values) {
  const entry = held.get(id);
  if (!entry) return;
  if (Object.keys(values).every((name) => entry[name] === values[name])) return;
  held.set(id, Object.freeze({ ...entry, ...values }));
  notify();
}

/**
 * The session a request starts in. Pass it to keepAccessToken with the reply,
 * so a token minted for a session that has since signed out is not kept.
 */
export function accessTokenSession() {
  return sessionEpoch;
}

/**
 * The restart that puts a new token into use, when the replaced one works
 * until then: if that restart fails, the replaced token stays the current one
 * and the new one never works. Null when the new token counts from the start.
 */
const pendingRestart = ({ operation, previousTokenExpiresAt }) =>
  previousTokenExpiresAt && operation?.action === "token_rotation"
    ? operation.seq ?? null
    : null;

function restartFailed(detail, seq) {
  if (seq === null) return false;
  if (detail.operation?.seq === seq)
    return detail.operation.status === "failed";
  return Boolean(
    detail.history?.some(
      (entry) => entry.seq === seq && entry.outcome === "failed",
    ),
  );
}

const ROTATION = "token_rotation";
const NOT_REPLACED = Object.freeze({
  replaced: false,
  worksUntil: null,
  byOther: false,
});
const REPLACED = Object.freeze({ replaced: true, worksUntil: null });

/**
 * What a newer token, made in another tab or by somebody else, did to the one
 * that came with change number `seq`. The server names every change of the
 * token by its number, never the token. It keeps one earlier token at most,
 * and says until when that one still works.
 *
 * A change that failed left the held token in use, or not: the record does not
 * say which. Without a live revision a new token is no change of its own, so
 * nothing here tells of it.
 *
 * `byOther`: the server says that somebody else than `by`, who made the held
 * one, made the newest.
 */
function replacementOf(detail, { seq, by }) {
  if (seq === null) return NOT_REPLACED;
  const { operation, history, previousTokenExpiresAt: until } = detail;
  const isNewer = (entry) => entry?.action === ROTATION && entry.seq > seq;
  const running = isNewer(operation) && isBusy(operation.status);
  const newer = (history ?? []).filter(isNewer).sort((a, b) => a.seq - b.seq);
  const ended = newer.map((entry) => entry.outcome === "live");
  const went = ended.filter(Boolean).length;
  // Until it is over, a change with a period for the earlier token keeps the
  // current one. One without ends it at once.
  const maker = (running ? operation : newer.filter((_, i) => ended[i]).at(-1))
    ?.by;
  const byOther = Boolean(by && maker && maker !== by);
  if (running && !until) return { ...REPLACED, byOther };
  if (went > 1 || (went === 1 && (!until || running || !ended.at(-1))))
    return { ...REPLACED, byOther };
  if (ended.length > went) return { ...NOT_REPLACED, doubtful: true };
  return went === 1
    ? { replaced: false, worksUntil: until, byOther }
    : NOT_REPLACED;
}

/**
 * Take the token out of a detail reply; returns the detail without it.
 * `owner` (`{ userId, organizationId }`) is who asked, as they were when the
 * request started. Nothing is held for an unknown person or organization, for
 * a person who is no longer signed in, or when sign-out ran while the request
 * was in flight (`session`, from accessTokenSession() at its start).
 */
export function keepAccessToken(detail, owner, session = sessionEpoch) {
  if (!detail || typeof detail !== "object") return detail;
  const { accessToken, ...rest } = detail;
  if (typeof accessToken !== "string" || !accessToken) {
    const entry = held.get(rest.id);
    // A replaced token never comes back, whatever an older answer says.
    if (!entry || entry.replaced) return rest;
    if (restartFailed(rest, entry.restart)) change(rest.id, { unused: true });
    else change(rest.id, replacementOf(rest, entry));
    return rest;
  }
  const userId = known(owner?.userId);
  const organizationId = known(owner?.organizationId);
  if (!rest.id || !userId || !organizationId) return rest;
  if (session !== sessionEpoch || !isSignedIn(userId)) return rest;
  held.set(
    rest.id,
    Object.freeze({
      token: accessToken,
      userId,
      organizationId,
      seq: rest.operation?.seq ?? null,
      // Who made it stands in the change that made it. Without a live revision
      // there is none, and the last change, long over, may be a colleague's.
      by: isBusy(rest.operation?.status) ? rest.operation.by ?? null : null,
      restart: pendingRestart(rest),
      saved: false,
      hidden: false,
      doubtful: false,
      asked: false,
      unused: false,
      ...NOT_REPLACED,
    }),
  );
  notify();
  return rest;
}

/**
 * What this tab holds for a deployment, when `owner` is the person who made
 * it, in the organization they made it in: the token, and whether it was
 * copied (`saved`), put away (`hidden`), may have been replaced (`doubtful`),
 * was replaced (`replaced`), works only until a time (`worksUntil`), or never
 * came into use (`unused`); whether the person asked for a new one here
 * without getting it (`asked`), and whether the newer one is somebody else's
 * (`byOther`). Null for anyone else.
 */
export function accessTokenEntry(id, owner) {
  const entry = held.get(id);
  if (!entry) return null;
  return entry.userId === known(owner?.userId) &&
    entry.organizationId === known(owner?.organizationId)
    ? entry
    : null;
}

/** The token of an entry, or null when calls with it are refused. */
export const usableToken = (entry) =>
  entry && !entry.unused && !entry.replaced ? entry.token : null;

/** The token `owner` can use now, or null. */
export function heldAccessToken(id, owner) {
  const entry = accessTokenEntry(id, owner);
  return usableToken(entry);
}

/** The token was copied: leaving the page no longer loses it. */
export function markAccessTokenSaved(id) {
  change(id, { saved: true });
}

/** The person says they have it: stop showing it. Studio can still use it. */
export function hideAccessToken(id) {
  change(id, { saved: true, hidden: true });
}

/** Done with the dialog that showed it: keep it on the page only if not copied. */
export function hideSavedAccessToken(id) {
  if (held.get(id)?.saved) hideAccessToken(id);
}

/**
 * A new token was asked for here and no answer came: this one may be replaced,
 * and then most likely by the token that did not reach this page.
 */
export function doubtAccessToken(id) {
  change(id, { doubtful: true, asked: true });
}

export function forgetAccessToken(id) {
  if (held.delete(id)) notify();
}

/** Drop what is held for anyone but `userId`, the person signed in here. */
export function forgetAccessTokensOfOthers(userId) {
  const others = [...held].filter(
    ([, entry]) => entry.userId !== known(userId),
  );
  others.forEach(([id]) => held.delete(id));
  if (others.length > 0) notify();
}

/**
 * Drop every held deployment access token and end the session, so a reply
 * still in flight cannot hold one afterwards (called on sign-out).
 */
export function forgetAllAccessTokens() {
  sessionEpoch += 1;
  if (held.size === 0) return;
  held.clear();
  notify();
}

export function subscribeAccessTokens(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function resetAccessTokensForTests() {
  held.clear();
  notify();
}
