import { useEffect, useState } from "react";
import posthog from "posthog-js";

// The `topicsTab` UI flag: the hub's Topics tab and pages, which also need
// the insightsHub flag. Read the same way as insightsHubFlag.js: on when the
// container environment (window.__FUTURE_AGI_CONFIG__.VITE_TOPICS_TAB,
// written by frontend/docker-entrypoint.sh) or build sets VITE_TOPICS_TAB=on
// (or true/1), a non-empty runtime value overriding the build setting; else
// the PostHog flag `topicsTab` (per organization). Tests use the override.
// The hub's gate has already waited for this organization's flags.

export const TOPICS_TAB_FLAG = "topicsTab";
const ON_VALUES = new Set(["on", "true", "1"]);
let override = null;
const listeners = new Set();

function configuredSetting() {
  try {
    const runtime =
      typeof window !== "undefined" ? window.__FUTURE_AGI_CONFIG__ : undefined;
    const runtimeValue = String(runtime?.VITE_TOPICS_TAB ?? "").trim();
    const value =
      runtimeValue !== "" ? runtimeValue : import.meta.env.VITE_TOPICS_TAB;
    return ON_VALUES.has(
      String(value ?? "")
        .trim()
        .toLowerCase(),
    );
  } catch {
    return false;
  }
}

export function isTopicsTabEnabled() {
  if (override !== null) return override;
  if (configuredSetting()) return true;
  try {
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
