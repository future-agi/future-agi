import { useEffect, useState } from "react";
import posthog from "posthog-js";
import {
  currentOrganizationGroup,
  organizationFlagsPending,
} from "src/utils/PostHog/organizationFlags";

// The `skillTraces` UI flag. The first rule that applies decides:
//   1. setSkillTracesOverride(true | false), for tests and previews;
//   2. PostHog answering false for `skillTraces` is the off switch. It turns
//      skill traces off on every build, including one that ships them on;
//   3. the container environment (window.__FUTURE_AGI_CONFIG__.VITE_SKILL_TRACES,
//      written by frontend/docker-entrypoint.sh) or deployment build sets
//      VITE_SKILL_TRACES=on (or true/1), which is how the E2E stack and
//      self-hosted installs enable it, since PostHog is not initialised there.
//      A non-empty runtime value overrides the build setting;
//   4. PostHog answering true turns them on once the signed-in organization's
//      flags have arrived. Until then PostHog may still hold the answer it
//      gave the previous organization.
// Anything else leaves skill traces off.
//
// posthog-js is read directly (not through the src/utils/PostHog index) so
// this module loads no app config: many suites mock src/config-global
// partially, and the flag must stay importable, and off, there.
// utils/PostHog/organizationFlags imports only posthog-js.
//
// The flag only hides or shows screens. Every runtime read is still
// authorized by the server against the projects the person can open.

export const SKILL_TRACES_FLAG = "skillTraces";

// A page that picks its landing tab from this flag waits this long for the
// organization's flags. After that, an answer that has not come counts as off.
export const SKILL_TRACES_FLAG_WAIT_MS = 4000;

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

function posthogLoaded() {
  try {
    return Boolean(posthog?.__loaded);
  } catch {
    return false;
  }
}

// What PostHog holds for the flag: true or false, or undefined when it has
// nothing to say (not initialised, not evaluated, no such flag, or the read
// failed). isFeatureEnabled keeps that undefined apart from false, and reads a
// variant name as true.
function remoteAnswer() {
  if (!posthogLoaded()) return undefined;
  try {
    return posthog.isFeatureEnabled(SKILL_TRACES_FLAG);
  } catch {
    return undefined;
  }
}

// An off that PostHog can no longer change: an override is set, or PostHog
// is not running in this build.
function offIsFinal() {
  return override !== null || !posthogLoaded();
}

/** Synchronous read, for helpers that are not hooks (for example traces.js). */
export function isSkillTracesEnabled() {
  if (override !== null) return override;
  const remote = remoteAnswer();
  if (remote === false) return false;
  if (configuredSetting()) return true;
  // While a new organization's flags are owed, a held "on" is not its answer.
  return Boolean(remote) && !organizationFlagsPending();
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

/**
 * `{ enabled, ready }`, for a page that makes a one-time choice from the flag,
 * such as the tab it opens on. `ready` is false only while PostHog is running
 * and the signed-in organization's flags have not arrived yet. It turns true
 * once the flag reads on, once a flags answer arrives for the organization
 * with no switch still pending, or after SKILL_TRACES_FLAG_WAIT_MS, and it
 * never turns false again.
 *
 * posthog-js calls a new onFeatureFlags subscriber at once with the answer it
 * already holds. Right after sign-in that is the previous identity's answer,
 * so a replay heard while an organization switch is pending does not count.
 */
export function useSkillTracesFlag() {
  const [state, setState] = useState(() => {
    const enabled = isSkillTracesEnabled();
    return { enabled, ready: enabled || offIsFinal() };
  });

  useEffect(() => {
    let mounted = true;
    let heardFlags = false;
    const refresh = (timedOut = false) => {
      if (!mounted) return;
      const enabled = isSkillTracesEnabled();
      // Read the latch now rather than when the answer came: this subscriber
      // can hear an answer before the subscriber that clears the latch does.
      const answered =
        heardFlags &&
        Boolean(currentOrganizationGroup()) &&
        !organizationFlagsPending();
      const settled = timedOut || enabled || offIsFinal() || answered;
      setState((previous) => {
        const ready = previous.ready || settled;
        if (previous.enabled === enabled && previous.ready === ready) {
          return previous;
        }
        return { enabled, ready };
      });
    };
    let replaying = false;
    const onFlags = () => {
      // The held answer replayed while subscribing is not the organization's.
      if (replaying && organizationFlagsPending()) return;
      heardFlags = true;
      refresh();
    };
    listeners.add(refresh);
    let unsubscribe;
    try {
      replaying = true;
      unsubscribe = posthogLoaded()
        ? posthog.onFeatureFlags(onFlags)
        : undefined;
    } catch {
      unsubscribe = undefined;
    } finally {
      replaying = false;
    }
    const timer = setTimeout(() => refresh(true), SKILL_TRACES_FLAG_WAIT_MS);
    refresh();
    return () => {
      mounted = false;
      clearTimeout(timer);
      listeners.delete(refresh);
      if (typeof unsubscribe === "function") unsubscribe();
    };
  }, []);

  return state;
}
