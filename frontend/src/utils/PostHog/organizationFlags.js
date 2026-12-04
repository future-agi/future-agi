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
  pending = true;
  let subscribing = true;
  const onFlags = () => {
    // The answer PostHog already held, replayed during subscribe.
    if (subscribing) return;
    pending = false;
    unsubscribe();
  };
  try {
    const stop = posthog.onFeatureFlags?.(onFlags);
    if (typeof stop === "function") {
      stopWatching = stop;
    } else {
      // Nothing can clear the latch, so do not hold gates on it.
      pending = false;
    }
  } catch {
    pending = false;
  } finally {
    subscribing = false;
  }
}

/** True from an organization switch until the next flags answer. */
export function organizationFlagsPending() {
  return pending;
}

/** Sign-out, and tests. */
export function clearOrganizationFlagsPending() {
  pending = false;
  unsubscribe();
}
