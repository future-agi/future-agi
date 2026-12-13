import { useEffect, useState } from "react";
import posthog from "posthog-js";
import { isTopicsTabEnabled, useTopicsTabEnabled } from "../topicsTabFlag";

// The `topicsCloseLoop` UI flag: the fix plan card and its Fix plan button on
// a topic page, which also need the topicsTab flag. On with the runtime
// setting VITE_TOPICS_CLOSE_LOOP=on (window.__FUTURE_AGI_CONFIG__, written at
// container start), the build env of the same name, or the PostHog flag
// `topicsCloseLoop` (per organization). Tests use the override.

export const TOPICS_CLOSE_LOOP_FLAG = "topicsCloseLoop";
let override = null;
const listeners = new Set();

function ownSetting() {
  if (override !== null) return override;
  try {
    const runtime =
      globalThis.window?.__FUTURE_AGI_CONFIG__?.VITE_TOPICS_CLOSE_LOOP;
    const env = String(
      String(runtime ?? "").trim() ||
        (import.meta.env.VITE_TOPICS_CLOSE_LOOP ?? ""),
    ).toLowerCase();
    if (["on", "true", "1"].includes(env.trim())) return true;
    return Boolean(
      posthog?.__loaded && posthog.isFeatureEnabled(TOPICS_CLOSE_LOOP_FLAG),
    );
  } catch {
    return false;
  }
}

export function isTopicsCloseLoopEnabled() {
  return ownSetting() && isTopicsTabEnabled();
}

export function setTopicsCloseLoopOverride(value) {
  override = value == null ? null : Boolean(value);
  listeners.forEach((listener) => listener());
}

export function useTopicsCloseLoopEnabled() {
  const topicsTab = useTopicsTabEnabled();
  const [enabled, setEnabled] = useState(ownSetting);
  useEffect(() => {
    const update = () => setEnabled(ownSetting());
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
  return enabled && topicsTab;
}
