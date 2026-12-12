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
//   1. the container environment (window.__FUTURE_AGI_CONFIG__.VITE_TOPICS_EXPLORE,
//      written by frontend/docker-entrypoint.sh) or build sets
//      VITE_TOPICS_EXPLORE=on (or true/1). A non-empty runtime value overrides
//      the build setting. Self-hosted installs and the E2E stack use this,
//      because PostHog is not initialised there;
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

function configuredSetting() {
  try {
    const runtime =
      typeof window !== "undefined" ? window.__FUTURE_AGI_CONFIG__ : undefined;
    const runtimeValue = String(runtime?.VITE_TOPICS_EXPLORE ?? "").trim();
    const value =
      runtimeValue !== "" ? runtimeValue : import.meta.env.VITE_TOPICS_EXPLORE;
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

// This flag alone, before the parent flags are applied. Right after an
// organization switch PostHog still holds the previous identity's answer, so
// its value counts only once the new organization's answer has arrived;
// `fresh` marks a read made on that answer.
function ownSetting(fresh = false) {
  if (override !== null) return override;
  if (configuredSetting()) return true;
  if (!fresh && organizationFlagsPending()) return false;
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
  return override !== null || configuredSetting() || !posthogLoaded();
}

/** Test and preview seam. `null` restores the real setting. */
export function setTopicsExploreOverride(value) {
  override = value === null || value === undefined ? null : Boolean(value);
  listeners.forEach((listener) => listener());
}

// `{ enabled, ready, flagsKnown }` for this flag alone; see
// useInsightsHubFlag for how the organization's flags answer is awaited.
// `flagsKnown` is true once that answer is in (or PostHog is not running, or
// the wait ran out), so a PostHog flag that reads off is final.
function useOwnFlag() {
  const [state, setState] = useState(() => {
    const enabled = ownSetting();
    return {
      enabled,
      ready: enabled || answerIsFinal(),
      flagsKnown: !posthogLoaded(),
    };
  });

  useEffect(() => {
    let active = true;
    let flagsArrived = false;
    const settle = (timedOut = false, fresh = false) => {
      if (!active) return;
      const enabled = ownSetting(fresh);
      const known =
        timedOut ||
        !posthogLoaded() ||
        (flagsArrived && hasOrganizationGroup());
      const settled = known || enabled || answerIsFinal();
      setState((previous) => {
        const ready = previous.ready || settled;
        const flagsKnown = previous.flagsKnown || known;
        return previous.enabled === enabled &&
          previous.ready === ready &&
          previous.flagsKnown === flagsKnown
          ? previous
          : { enabled, ready, flagsKnown };
      });
    };
    let subscribing = false;
    const onFlags = () => {
      // A stale answer replayed during subscribe is not the organization's.
      if (subscribing && organizationFlagsPending()) return;
      flagsArrived = true;
      // Any other answer is current, even if this subscriber runs before the
      // pending latch has cleared.
      settle(false, true);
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
 * topicsTab and this flag are all on. Once the hub has answered, it is ready
 * as soon as one of the three is known to be off. topicsTab has no waiting
 * state of its own, and a hub turned on by runtime config or the build does
 * not wait for PostHog, so a topicsTab that reads off counts only once this
 * organization's flags are known.
 */
export function useTopicsExploreFlag() {
  const hub = useInsightsHubFlag();
  const topics = useTopicsTabEnabled();
  const own = useOwnFlag();
  const enabled = hub.enabled && topics && own.enabled;
  const offKnown =
    !hub.enabled || (!topics && own.flagsKnown) || (!own.enabled && own.ready);
  const ready = enabled || (hub.ready && offKnown);
  return { enabled, ready };
}

/** Hook form for entry points: true only once the flag is known to be on. */
export function useTopicsExploreEnabled() {
  return useTopicsExploreFlag().enabled;
}
