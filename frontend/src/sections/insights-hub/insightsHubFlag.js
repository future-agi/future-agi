import { useEffect, useState } from "react";
import posthog from "posthog-js";
import { organizationFlagsPending } from "src/utils/PostHog/organizationFlags";

// The `insightsHub` UI flag: the top-level Insights hub page, its nav item and
// the project tab bar's link-out. Same pattern as skills/runtime/skillTracesFlag.js.
//
// The flag is OFF unless one of these turns it on:
//   1. the container environment (window.__FUTURE_AGI_CONFIG__.VITE_INSIGHTS_HUB,
//      written by frontend/docker-entrypoint.sh) or build sets
//      VITE_INSIGHTS_HUB=on (or true/1). A non-empty runtime value overrides
//      the build setting. Self-hosted installs and the E2E stack use this,
//      because PostHog is not initialised there;
//   2. the PostHog feature flag `insightsHub` is on. On the hosted app it can
//      be turned on for one organization at a time through the `organization`
//      group that utils/PostHog/posthog.js sets at sign-in.
// Tests use `setInsightsHubOverride(true | false | null)`.
//
// posthog-js is read directly (not through the src/utils/PostHog index) so
// this module loads no app config and stays importable, and off, in suites
// that mock it. utils/PostHog/organizationFlags imports only posthog-js.
//
// The flag only shows or hides screens. Each tab keeps its own capability
// gate, and every read is still authorized by the server.

export const INSIGHTS_HUB_FLAG = "insightsHub";

// How long a page waits for PostHog to deliver this organization's flags
// before it treats the hub as off.
export const INSIGHTS_HUB_FLAG_WAIT_MS = 4000;

const ON_VALUES = new Set(["on", "true", "1"]);
let override = null;
const listeners = new Set();

function configuredSetting() {
  try {
    const runtime =
      typeof window !== "undefined" ? window.__FUTURE_AGI_CONFIG__ : undefined;
    const runtimeValue = String(runtime?.VITE_INSIGHTS_HUB ?? "").trim();
    const value =
      runtimeValue !== "" ? runtimeValue : import.meta.env.VITE_INSIGHTS_HUB;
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

function hasOrganizationGroup() {
  try {
    return Boolean(posthog.getGroups?.()?.organization);
  } catch {
    return false;
  }
}

/** Synchronous read, for helpers that are not hooks. */
export function isInsightsHubEnabled() {
  if (override !== null) return override;
  if (configuredSetting()) return true;
  try {
    return Boolean(
      posthogLoaded() && posthog.isFeatureEnabled(INSIGHTS_HUB_FLAG),
    );
  } catch {
    return false;
  }
}

// Off is final unless PostHog is running and may still turn the flag on.
function answerIsFinal() {
  return override !== null || configuredSetting() || !posthogLoaded();
}

/** Test and preview seam. `null` restores the real setting. */
export function setInsightsHubOverride(value) {
  override = value === null || value === undefined ? null : Boolean(value);
  listeners.forEach((listener) => listener());
}

/**
 * `{ enabled, ready }`. `ready` is false only while PostHog is running but
 * has not yet delivered flags for the signed-in organization: it waits for a
 * flags answer that arrives after the `organization` group is set. It turns
 * true then, or after INSIGHTS_HUB_FLAG_WAIT_MS.
 *
 * posthog-js calls a new onFeatureFlags subscriber at once with the answer
 * it already holds. That replay counts only when no organization switch is
 * waiting for its flags (a returning user's persisted answer); right after
 * sign-in it is the previous identity's answer, so the hook waits for the
 * next one. A flags answer requested before sign-in but delivered after it
 * can still settle the gate as off; a reload then picks up the persisted
 * flags.
 */
export function useInsightsHubFlag() {
  const [state, setState] = useState(() => {
    const enabled = isInsightsHubEnabled();
    return { enabled, ready: enabled || answerIsFinal() };
  });

  useEffect(() => {
    let active = true;
    let flagsArrived = false;
    const settle = (timedOut = false) => {
      if (!active) return;
      const enabled = isInsightsHubEnabled();
      const settled =
        timedOut ||
        enabled ||
        answerIsFinal() ||
        (flagsArrived && hasOrganizationGroup());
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
      unsubscribe = posthogLoaded()
        ? posthog.onFeatureFlags(onFlags)
        : undefined;
    } catch {
      unsubscribe = undefined;
    } finally {
      subscribing = false;
    }
    const timer = setTimeout(() => settle(true), INSIGHTS_HUB_FLAG_WAIT_MS);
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

/** Hook form for entry points: true only once the flag is known to be on. */
export function useInsightsHubEnabled() {
  return useInsightsHubFlag().enabled;
}
