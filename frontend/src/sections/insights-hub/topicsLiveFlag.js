import { useEffect, useState } from "react";
import posthog from "posthog-js";
import { organizationFlagsPending } from "src/utils/PostHog/organizationFlags";
import { useTopicsExploreEnabled } from "./topicsExploreFlag";

// Live processing is a separate rollout. A deployment can keep report-based
// Topics without enrolling projects, loading a model, or writing any facts.
export function isTopicsLiveEnabled() {
  const runtime = globalThis.window?.__FUTURE_AGI_CONFIG__?.VITE_TOPICS_LIVE;
  const configured =
    String(runtime ?? "").trim() || import.meta.env.VITE_TOPICS_LIVE;
  if (configured != null && String(configured).trim() !== "") {
    return ["1", "on", "true"].includes(
      String(configured).trim().toLowerCase(),
    );
  }
  try {
    return Boolean(
      posthog?.__loaded &&
        !organizationFlagsPending() &&
        posthog.getGroups?.()?.organization &&
        posthog.isFeatureEnabled("topicsLive"),
    );
  } catch {
    return false;
  }
}

export function useTopicsLiveEnabled() {
  const explore = useTopicsExploreEnabled();
  const [enabled, setEnabled] = useState(isTopicsLiveEnabled);
  useEffect(() => {
    const refresh = () => setEnabled(isTopicsLiveEnabled());
    let unsubscribe;
    try {
      if (posthog?.__loaded) unsubscribe = posthog.onFeatureFlags(refresh);
    } catch {
      // The runtime switch remains available without analytics.
    }
    refresh();
    return () => {
      if (typeof unsubscribe === "function") unsubscribe();
    };
  }, []);
  return explore && enabled;
}
