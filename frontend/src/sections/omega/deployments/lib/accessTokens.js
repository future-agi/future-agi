// A deployment's access token is shown once, in the reply that minted it (a
// first deploy or a rotation). This page keeps it in a module closure, keyed
// by deployment id, so it can be copied and handed to Studio while this tab is
// open. It is never written to storage, a query cache, a URL path or a log;
// a reload forgets it.

const held = new Map();
const listeners = new Set();

const notify = () => listeners.forEach((listener) => listener());
const known = (value) =>
  value === undefined || value === null || value === "" ? null : String(value);

/**
 * Take the token out of a detail reply; returns the detail without it.
 * Optional `identity` (`{ userId, organizationId }`) binds the token to the
 * active user and organization so another signed-in identity cannot read it.
 */
export function keepAccessToken(detail, identity = {}) {
  if (!detail || typeof detail !== "object") return detail;
  const { accessToken, ...rest } = detail;
  if (typeof accessToken === "string" && accessToken && rest.id) {
    held.set(rest.id, {
      token: accessToken,
      userId: known(identity.userId ?? rest.userId),
      organizationId: known(identity.organizationId ?? rest.organizationId),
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

export function forgetAccessToken(id) {
  if (held.delete(id)) notify();
}

/** Drop every held deployment access token (called on sign-out). */
export function forgetAllAccessTokens() {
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
