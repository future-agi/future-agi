import { useEffect, useState } from "react";
import posthog from "posthog-js";

// The `skillTraces` UI flag (SKILL-TRACES §7, §10 "The skillTraces flag",
// verification item V12).
//
// V12 finding: at 8254acd488 the Skills UI had no feature-flag mechanism of
// its own, and nothing in the app called the PostHog flag helpers. This module
// is therefore the flag's single definition. Lane ST10 owns it; ST9 and UXF5
// only read it through `useSkillTracesEnabled()` or `isSkillTracesEnabled()`.
//
// The flag is OFF unless one of these turns it on:
//   1. the container environment (window.__FUTURE_AGI_CONFIG__.VITE_SKILL_TRACES,
//      written by frontend/docker-entrypoint.sh) or deployment build sets
//      VITE_SKILL_TRACES=on (or true/1), which is how the E2E stack and
//      self-hosted installs enable it, since PostHog is not initialised there.
//      A non-empty runtime value overrides the build setting;
//   2. the PostHog feature flag `skillTraces` is on for the workspace.
// Tests use `setSkillTracesOverride(true | false | null)`.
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

function configuredSetting() {
  try {
    const runtime =
      typeof window !== "undefined" ? window.__FUTURE_AGI_CONFIG__ : undefined;
    const runtimeValue = String(runtime?.VITE_SKILL_TRACES ?? "").trim();
    const value =
      runtimeValue !== "" ? runtimeValue : import.meta.env.VITE_SKILL_TRACES;
    return ON_VALUES.has(
      String(value ?? "")
        .trim()
        .toLowerCase(),
    );
  } catch {
    return false;
  }
}

/** Synchronous read, for helpers that are not hooks (for example traces.js). */
export function isSkillTracesEnabled() {
  if (override !== null) return override;
  if (configuredSetting()) return true;
  try {
    return Boolean(
      posthog?.__loaded && posthog.isFeatureEnabled(SKILL_TRACES_FLAG),
    );
  } catch {
    return false;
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
      unsubscribe = posthog?.__loaded
        ? posthog.onFeatureFlags(update)
        : undefined;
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
