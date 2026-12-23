// A deployment's access token is shown once, in the reply that minted it (a
// first deploy or a rotation). This page keeps it in a module closure, keyed
// by deployment id, so it can be copied and handed to Studio while this tab is
// open. It is never written to storage, a query cache, a URL path or a log;
// a reload forgets it, so until it has been copied the browser asks before the
// page goes away.

const held = new Map();
const listeners = new Set();
// Bumped on sign-out. A reply that left before sign-out and arrives after it
// belongs to the previous session: its token is dropped, never held.
let sessionEpoch = 0;

const askBeforeLeaving = (event) => {
  event.preventDefault();
  // Chromium shows its question only for a set returnValue.
  event.returnValue = "";
};
let asking = false;

function guardUnsaved() {
  if (typeof window === "undefined") return;
  const unsaved = [...held.values()].some((entry) => !entry.saved);
  if (unsaved === asking) return;
  asking = unsaved;
  if (unsaved) window.addEventListener("beforeunload", askBeforeLeaving);
  else window.removeEventListener("beforeunload", askBeforeLeaving);
}

const notify = () => {
  guardUnsaved();
  listeners.forEach((listener) => listener());
};
const known = (value) =>
  value === undefined || value === null || value === "" ? null : String(value);

/**
 * The session a request starts in. Pass it to keepAccessToken with the reply,
 * so a token minted for a session that has since signed out is not kept.
 */
export function accessTokenSession() {
  return sessionEpoch;
}

/**
 * Take the token out of a detail reply; returns the detail without it.
 * Optional `identity` (`{ userId, organizationId }`) binds the token to the
 * active user and organization so another signed-in identity cannot read it.
 * Optional `session` (from accessTokenSession() when the request started)
 * drops the token when sign-out ran while the request was in flight; the
 * detail still comes back without it.
 */
export function keepAccessToken(detail, identity = {}, session = sessionEpoch) {
  if (!detail || typeof detail !== "object") return detail;
  const { accessToken, ...rest } = detail;
  if (session !== sessionEpoch) return rest;
  if (typeof accessToken === "string" && accessToken && rest.id) {
    held.set(rest.id, {
      token: accessToken,
      userId: known(identity.userId ?? rest.userId),
      organizationId: known(identity.organizationId ?? rest.organizationId),
      saved: false,
      hidden: false,
    });
    notify();
  }
  return rest;
}

export function heldAccessToken(id, identity) {
  const entry = held.get(id);
  if (!entry) return null;
  if (identity) {
    const userId = known(identity.userId);
    const organizationId = known(identity.organizationId);
    if (entry.userId && userId !== entry.userId) return null;
    if (entry.organizationId && organizationId !== entry.organizationId)
      return null;
  }
  return entry.token;
}

/** The token was copied: leaving the page no longer loses it. */
export function markAccessTokenSaved(id) {
  const entry = held.get(id);
  if (!entry || entry.saved) return;
  entry.saved = true;
  notify();
}

/** The person says they have it: stop showing it. Studio can still use it. */
export function hideAccessToken(id) {
  const entry = held.get(id);
  if (!entry) return;
  entry.saved = true;
  entry.hidden = true;
  notify();
}

/** Done with the dialog that showed it: keep it on the page only if not copied. */
export function hideSavedAccessToken(id) {
  if (held.get(id)?.saved) hideAccessToken(id);
}

/** The token to show, or null once the person has put it away. */
export function shownAccessToken(id) {
  return held.get(id)?.hidden ? null : heldAccessToken(id);
}

export function forgetAccessToken(id) {
  if (held.delete(id)) notify();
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
