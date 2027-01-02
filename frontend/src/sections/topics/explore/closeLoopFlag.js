import { useSyncExternalStore } from "react";
import { isTopicsTabEnabled, useTopicsTabEnabled } from "../topicsTabFlag";

// The `topicsCloseLoop` UI flag: the fix plan card and its Fix plan button on
// a topic page, which also need the topicsTab flag. Always on by default
// (independent of PostHog); turn off with VITE_TOPICS_CLOSE_LOOP=off (runtime
// window.__FUTURE_AGI_CONFIG__ or build env). Tests use the override.

export const TOPICS_CLOSE_LOOP_FLAG = "topicsCloseLoop";
const ON_VALUES = new Set(["on", "true", "1"]);
let override = null;
const listeners = new Set();

function ownSetting() {
  if (override !== null) return override;
  try {
    const runtime =
      globalThis.window?.__FUTURE_AGI_CONFIG__?.VITE_TOPICS_CLOSE_LOOP;
    const setting =
      String(runtime ?? "").trim() ||
      String(import.meta.env.VITE_TOPICS_CLOSE_LOOP ?? "").trim();
    if (setting === "") return true;
    return ON_VALUES.has(setting.toLowerCase());
  } catch {
    return true;
  }
}

function subscribe(listener) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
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
  const enabled = useSyncExternalStore(subscribe, ownSetting);
  return enabled && topicsTab;
}
