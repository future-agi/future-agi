import { useEffect, useState } from "react";
import posthog from "posthog-js";

// The `topicsTab` UI flag: the hub's Topics tab and pages, which also need
// the insightsHub flag. On with the build env VITE_TOPICS_TAB=on, or the
// PostHog flag `topicsTab` (per organization). Tests use the override.
// The hub's gate has already waited for this organization's flags.

export const TOPICS_TAB_FLAG = "topicsTab";
let override = null;
const listeners = new Set();

export function isTopicsTabEnabled() {
  if (override !== null) return override;
  try {
    const env = String(import.meta.env.VITE_TOPICS_TAB ?? "").toLowerCase();
    if (["on", "true", "1"].includes(env.trim())) return true;
    return Boolean(
      posthog?.__loaded && posthog.isFeatureEnabled(TOPICS_TAB_FLAG),
    );
  } catch {
    return false;
  }
}

export function setTopicsTabOverride(value) {
  override = value == null ? null : Boolean(value);
  listeners.forEach((listener) => listener());
}

export function useTopicsTabEnabled() {
  const [enabled, setEnabled] = useState(isTopicsTabEnabled);
  useEffect(() => {
    const update = () => setEnabled(isTopicsTabEnabled());
    listeners.add(update);
    let unsubscribe;
    try {
      if (posthog?.__loaded) unsubscribe = posthog.onFeatureFlags(update);
    } catch {
      unsubscribe = undefined;
    }
    update();
    return () => {
      listeners.delete(update);
      if (typeof unsubscribe === "function") unsubscribe();
    };
  }, []);
  return enabled;
}
