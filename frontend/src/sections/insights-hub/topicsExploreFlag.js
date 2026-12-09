import { useEffect, useState } from "react";
import posthog from "posthog-js";
import { organizationFlagsPending } from "src/utils/PostHog/organizationFlags";
import { isInsightsHubEnabled, useInsightsHubFlag } from "./insightsHubFlag";
import { isTopicsTabEnabled, useTopicsTabEnabled } from "./topicsTabFlag";

// The `topicsExplore` UI flag: the explore views on the hub's Topics pages.
// Same pattern as insightsHubFlag.js, and it needs both the insightsHub and
// topicsTab flags on too: without the Topics pages there is nothing to explore.
//
// The flag is OFF unless one of these turns it on:
//   1. the build sets VITE_TOPICS_EXPLORE=on (or true/1), for self-hosted
//      installs and the E2E stack, where PostHog is not initialised;
//   2. the PostHog feature flag `topicsExplore` is on, which the hosted app
//      can target per organization through the `organization` group.
// Tests use `setTopicsExploreOverride(true | false | null)`.
//
// The flag only shows or hides screens. The Topics pages keep their
// capability gate, and the server authorizes every read.

export const TOPICS_EXPLORE_FLAG = "topicsExplore";

// How long a page waits for PostHog to deliver this organization's flags.
export const TOPICS_EXPLORE_FLAG_WAIT_MS = 4000;

const ON_VALUES = new Set(["on", "true", "1"]);
let override = null;
const listeners = new Set();

function buildSetting() {
  try {
    const value = import.meta.env.VITE_TOPICS_EXPLORE;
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

// This flag alone, before the parent flags are applied.
function ownSetting() {
  if (override !== null) return override;
  if (buildSetting()) return true;
  try {
    return Boolean(
      posthogLoaded() && posthog.isFeatureEnabled(TOPICS_EXPLORE_FLAG),
    );
  } catch {
    return false;
  }
}

/** Synchronous read: on only when insightsHub and topicsTab are on as well. */
export function isTopicsExploreEnabled() {
  return isInsightsHubEnabled() && isTopicsTabEnabled() && ownSetting();
}

// Off is final unless PostHog is running and may still turn the flag on.
function answerIsFinal() {
  return override !== null || buildSetting() || !posthogLoaded();
}

/** Test and preview seam. `null` restores the real setting. */
export function setTopicsExploreOverride(value) {
  override = value === null || value === undefined ? null : Boolean(value);
  listeners.forEach((listener) => listener());
}

// `{ enabled, ready }` for this flag alone; see useInsightsHubFlag for how
// the organization's flags answer is awaited.
function useOwnFlag() {
  const [state, setState] = useState(() => {
    const enabled = ownSetting();
    return { enabled, ready: enabled || answerIsFinal() };
  });

  useEffect(() => {
    let active = true;
    let flagsArrived = false;
    const settle = (timedOut = false) => {
      if (!active) return;
      const enabled = ownSetting();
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
    const timer = setTimeout(() => settle(true), TOPICS_EXPLORE_FLAG_WAIT_MS);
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

/**
 * `{ enabled, ready }` for the explore views: enabled only when the hub,
 * topicsTab and this flag are all on. It is ready once the answers are known,
 * or as soon as the hub or topicsTab reads off. topicsTab has no waiting state
 * of its own; it relies on the hub's gate having waited for the flags.
 */
export function useTopicsExploreFlag() {
  const hub = useInsightsHubFlag();
  const topics = useTopicsTabEnabled();
  const own = useOwnFlag();
  const enabled = hub.enabled && topics && own.enabled;
  const ready =
    enabled || (hub.ready && (!hub.enabled || !topics || own.ready));
  return { enabled, ready };
}

/** Hook form for entry points: true only once the flag is known to be on. */
export function useTopicsExploreEnabled() {
  return useTopicsExploreFlag().enabled;
}
