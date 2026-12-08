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
