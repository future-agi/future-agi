import posthog from "posthog-js";

// Whether PostHog still owes the flags for an `organization` group set at
// sign-in. Flag gates read it to tell a stale answer from the organization's.
//
// posthog-js keeps the last flags answer, and onFeatureFlags() calls a new
// subscriber at once with it. After posthog.group() switches the
// organization, that held answer is still the one for the previous identity
// (for example the signed-out visitor on the login page) until the reload
// that group() schedules comes back. This latch is set when the organization
// group changes and cleared by the next flags answer after that.
//
// This module imports only posthog-js, so flag modules that must load no app
// config can read it.

let pending = false;
let stopWatching = null;
const listeners = new Set();

// Tells subscribers when the latch turns on or off.
function setPending(value) {
  if (pending === value) return;
  pending = value;
  listeners.forEach((listener) => {
    try {
      listener();
    } catch {
      // One subscriber's failure must not stop the others.
    }
  });
}

function unsubscribe() {
  const stop = stopWatching;
  stopWatching = null;
  try {
    if (typeof stop === "function") stop();
  } catch {
    // Nothing to undo.
  }
}

/** The `organization` group PostHog holds now, or null. */
export function currentOrganizationGroup() {
  try {
    return posthog.getGroups?.()?.organization ?? null;
  } catch {
    return null;
  }
}

/** Call after posthog.group() has switched the organization. */
export function markOrganizationFlagsPending() {
  unsubscribe();
  let subscribing = true;
  let armed = false;
  const onFlags = () => {
    // The answer PostHog already held, replayed during subscribe.
    if (subscribing) return;
    unsubscribe();
    setPending(false);
  };
  try {
    const stop = posthog.onFeatureFlags?.(onFlags);
    if (typeof stop === "function") {
      stopWatching = stop;
      armed = true;
    }
    // Otherwise nothing can clear the latch, so do not hold gates on it.
  } catch {
    armed = false;
  } finally {
    subscribing = false;
  }
  setPending(armed);
}

/** True from an organization switch until the next flags answer. */
export function organizationFlagsPending() {
  return pending;
}

/**
 * Calls `listener` whenever organizationFlagsPending() changes; returns the
 * unsubscribe function (the useSyncExternalStore shape).
 */
export function subscribeOrganizationFlagsPending(listener) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Sign-out, and tests. */
export function clearOrganizationFlagsPending() {
  unsubscribe();
  setPending(false);
}
