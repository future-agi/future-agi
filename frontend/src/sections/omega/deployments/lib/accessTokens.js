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
  const unsaved = [...held.values()].some((entry) => !entry.saved);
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
    const seq = held.get(rest.id)?.restart ?? null;
    if (restartFailed(rest, seq)) change(rest.id, { unused: true });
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
      restart: pendingRestart(rest),
      saved: false,
      hidden: false,
      doubtful: false,
      unused: false,
    }),
  );
  notify();
  return rest;
}

/**
 * What this tab holds for a deployment, when `owner` is the person who made
 * it, in the organization they made it in: the token, and whether it was
 * copied (`saved`), put away (`hidden`), may have been replaced (`doubtful`)
 * or never came into use (`unused`). Null for anyone else.
 */
export function accessTokenEntry(id, owner) {
  const entry = held.get(id);
  if (!entry) return null;
  return entry.userId === known(owner?.userId) &&
    entry.organizationId === known(owner?.organizationId)
    ? entry
    : null;
}

/** The token `owner` can use now, or null. */
export function heldAccessToken(id, owner) {
  const entry = accessTokenEntry(id, owner);
  return entry && !entry.unused ? entry.token : null;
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

/** A new token was asked for and no answer came: this one may be replaced. */
export function doubtAccessToken(id) {
  change(id, { doubtful: true });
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
