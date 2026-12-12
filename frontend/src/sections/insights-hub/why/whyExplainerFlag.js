import { useEffect, useState, useSyncExternalStore } from "react";
import posthog from "posthog-js";
import {
  organizationFlagsPending,
  subscribeOrganizationFlagsPending,
} from "src/utils/PostHog/organizationFlags";
import { isInsightsHubEnabled, useInsightsHubFlag } from "../insightsHubFlag";

// The `whyExplainer` UI flag: the change explainer page under the hub's
// Reports tab. Same pattern as insightsHubFlag.js, and it needs that flag on
// too: without the hub there is no page to put the explainer in.
//
// The flag is OFF unless one of these turns it on:
//   1. the container environment (window.__FUTURE_AGI_CONFIG__.VITE_WHY_EXPLAINER,
//      written by frontend/docker-entrypoint.sh) or build sets
//      VITE_WHY_EXPLAINER=on (or true/1). A non-empty runtime value overrides
//      the build setting. Self-hosted installs and the E2E stack use this,
//      because PostHog is not initialised there;
//   2. the PostHog feature flag `whyExplainer` is on, which the hosted app can
//      target per organization through the `organization` group.
// Tests use `setWhyExplainerOverride(true | false | null)`.
//
// The flag only shows or hides the page. The route keeps the Insights
// capability gate, and the server authorizes every read.

export const WHY_EXPLAINER_FLAG = "whyExplainer";

// How long a page waits for PostHog to deliver this organization's flags.
export const WHY_EXPLAINER_FLAG_WAIT_MS = 4000;

const ON_VALUES = new Set(["on", "true", "1"]);
let override = null;
const listeners = new Set();

function configuredSetting() {
  try {
    const runtime =
      typeof window !== "undefined" ? window.__FUTURE_AGI_CONFIG__ : undefined;
    const runtimeValue = String(runtime?.VITE_WHY_EXPLAINER ?? "").trim();
    const value =
      runtimeValue !== "" ? runtimeValue : import.meta.env.VITE_WHY_EXPLAINER;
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

// This flag alone, before the hub flag is applied.
function ownSetting() {
  if (override !== null) return override;
  if (configuredSetting()) return true;
  try {
    return Boolean(
      posthogLoaded() && posthog.isFeatureEnabled(WHY_EXPLAINER_FLAG),
    );
  } catch {
    return false;
  }
}

/** Synchronous read: on only when the hub flag is on as well. */
export function isWhyExplainerEnabled() {
  return isInsightsHubEnabled() && ownSetting();
}

// Off is final unless PostHog is running and may still turn the flag on.
function answerIsFinal() {
  return override !== null || configuredSetting() || !posthogLoaded();
}

/** Test and preview seam. `null` restores the real setting. */
export function setWhyExplainerOverride(value) {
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
    const timer = setTimeout(() => settle(true), WHY_EXPLAINER_FLAG_WAIT_MS);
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
 * `{ enabled, ready }` for the explainer: enabled only when both the hub and
 * this flag are on. It is ready once both answers are known, or as soon as
 * the hub is known to be off.
 */
export function useWhyExplainerFlag() {
  const hub = useInsightsHubFlag();
  const own = useOwnFlag();
  const enabled = hub.enabled && own.enabled;
  const ready = enabled || (hub.ready && (!hub.enabled || own.ready));
  return { enabled, ready };
}

/**
 * Whether the route tree holds the explainer route: while either answer is
 * still on its way it does, so a deep link from a flagged organization waits
 * on the page's loader instead of reaching the 404. Once the flag is known to
 * be off the route is gone and its URLs fall through to the 404 as before.
 *
 * The Router mounts this hook once, before sign-in, so its first answer can be
 * the signed-out visitor's. After sign-in or an organization switch the route
 * is held again until that organization's flags arrive.
 *
 * The flags are also read at render: the latch clearing and the hooks' own
 * state are separate updates, and a render between them must not drop the
 * route (and send its URL to the 404) for a flag that has just turned on.
 */
export function useWhyExplainerRoute() {
  const { enabled, ready } = useWhyExplainerFlag();
  const pending = useSyncExternalStore(
    subscribeOrganizationFlagsPending,
    organizationFlagsPending,
  );
  return enabled || !ready || pending || isWhyExplainerEnabled();
}
