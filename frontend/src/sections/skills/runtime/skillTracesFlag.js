import { useEffect, useState } from "react";
import posthog from "posthog-js";
import { organizationFlagsPending } from "src/utils/PostHog/organizationFlags";

// The `skillTraces` UI flag, decided in this order:
//   1. a test or preview override (setSkillTracesOverride);
//   2. the PostHog flag set to false turns skill traces off, even on a build
//      that turns them on;
//   3. the build setting VITE_SKILL_TRACES=on|true|1 turns them on;
//   4. the PostHog flag set to true turns them on, except while the flags for
//      a newly selected organization are still loading: the answer PostHog
//      holds then may be the previous organization's.
// With neither the build setting nor the PostHog flag, skill traces are off.
//
// posthog-js is read directly (not through src/utils/PostHog) so this module
// loads no app config: many suites mock src/config-global partially, and the
// flag must stay importable, and off, there.
//
// The flag only hides or shows screens. Every runtime read is still
// authorized by the server against the projects the person can open.

export const SKILL_TRACES_FLAG = "skillTraces";

// How long a page that lands on a tab by this flag waits for PostHog to
// deliver this organization's flags before it treats skill traces as off.
export const SKILL_TRACES_FLAG_WAIT_MS = 4000;

const ON_VALUES = new Set(["on", "true", "1"]);
let override = null;
const listeners = new Set();

function buildSetting() {
  try {
    const value = import.meta.env.VITE_SKILL_TRACES;
    return ON_VALUES.has(String(value ?? "").trim().toLowerCase());
  } catch {
    return false;
  }
}

function posthogLoaded() {
  try {
    return Boolean(posthog?.__loaded);
  } catch {
    return false;
  }
}

function hasOrganizationGroup() {
  try {
    return Boolean(posthog.getGroups?.()?.organization);
  } catch {
    return false;
  }
}

// Off is final unless PostHog is running and may still turn the flag on.
function answerIsFinal() {
  return override !== null || !posthogLoaded();
}

/** Synchronous read, for helpers that are not hooks (for example traces.js). */
export function isSkillTracesEnabled() {
  if (override !== null) return override;
  const buildEnabled = buildSetting();
  try {
    if (!posthog?.__loaded) return buildEnabled;
    const flag = posthog.getFeatureFlag(SKILL_TRACES_FLAG);
    if (flag === false) return false;
    // A cached flag may still belong to the previous organization.
    return buildEnabled || (Boolean(flag) && !organizationFlagsPending());
  } catch {
    return buildEnabled;
  }
}

/** Test and preview seam. `null` restores the real setting. */
export function setSkillTracesOverride(value) {
  override = value === null || value === undefined ? null : Boolean(value);
  listeners.forEach((listener) => listener());
}

/** Hook form: re-renders when PostHog flags load or the override changes. */
export function useSkillTracesEnabled() {
  const [enabled, setEnabled] = useState(isSkillTracesEnabled);
  useEffect(() => {
    let active = true;
    const update = () => {
      if (active) setEnabled(isSkillTracesEnabled());
    };
    listeners.add(update);
    let unsubscribe;
    try {
      unsubscribe = posthog?.__loaded ? posthog.onFeatureFlags(update) : undefined;
    } catch {
      unsubscribe = undefined;
    }
    update();
    return () => {
      active = false;
      listeners.delete(update);
      if (typeof unsubscribe === "function") unsubscribe();
    };
  }, []);
  return enabled;
}

/**
 * `{ enabled, ready }`, for a page that makes a one-time choice from the flag.
 * `ready` is false only while PostHog is running but has not yet delivered
 * the flags for the signed-in organization. It turns true when the flag is
 * on, when a flags answer arrives for the organization with nothing owed, or
 * after SKILL_TRACES_FLAG_WAIT_MS, and then stays true.
 *
 * posthog-js calls a new onFeatureFlags subscriber at once with the answer it
 * already holds. Right after sign-in that is the previous identity's answer,
 * so it does not count while an organization switch is waiting for its flags.
 */
export function useSkillTracesFlag() {
  const [state, setState] = useState(() => {
    const enabled = isSkillTracesEnabled();
    return { enabled, ready: enabled || answerIsFinal() };
  });

  useEffect(() => {
    let active = true;
    let flagsArrived = false;
    const settle = (timedOut = false) => {
      if (!active) return;
      const enabled = isSkillTracesEnabled();
      // The latch is read again: this subscriber may hear a flags answer
      // before the one that clears it.
      const settled =
        timedOut ||
        enabled ||
        answerIsFinal() ||
        (flagsArrived &&
          hasOrganizationGroup() &&
          !organizationFlagsPending());
      setState((previous) => {
        const ready = previous.ready || settled;
        return previous.enabled === enabled && previous.ready === ready
          ? previous
          : { enabled, ready };
      });
    };
    let subscribing = false;
    const onFlags = () => {
      // A stale answer replayed during subscribe is not the organization's.
      if (subscribing && organizationFlagsPending()) return;
      flagsArrived = true;
      settle();
    };
    listeners.add(settle);
    let unsubscribe;
    try {
      subscribing = true;
      unsubscribe = posthogLoaded() ? posthog.onFeatureFlags(onFlags) : undefined;
    } catch {
      unsubscribe = undefined;
    } finally {
      subscribing = false;
    }
    const timer = setTimeout(() => settle(true), SKILL_TRACES_FLAG_WAIT_MS);
    settle();
    return () => {
      active = false;
      clearTimeout(timer);
      listeners.delete(settle);
      if (typeof unsubscribe === "function") unsubscribe();
    };
  }, []);

  return state;
}
