import { useSyncExternalStore } from "react";

// The `insightsHub` UI flag: the top-level Insights hub page, its nav item and
// the project tab bar's link-out.
//
// On by default everywhere (Cloud and self-hosted), independent of PostHog.
// Turn off only via an explicit kill switch:
//   1. the container environment (window.__FUTURE_AGI_CONFIG__.VITE_INSIGHTS_HUB,
//      written by frontend/docker-entrypoint.sh) or build sets a non-empty
//      off value (e.g. VITE_INSIGHTS_HUB=off / false / 0). A non-empty runtime
//      value overrides the build setting.
// Tests use `setInsightsHubOverride(true | false | null)`.
//
// The flag only shows or hides screens. Each tab keeps its own capability
// gate, and every read is still authorized by the server.

export const INSIGHTS_HUB_FLAG = "insightsHub";

// Kept for backward compatibility with callers/tests; the flag settles
// synchronously without waiting on PostHog.
export const INSIGHTS_HUB_FLAG_WAIT_MS = 4000;

const ON_VALUES = new Set(["on", "true", "1"]);
let override = null;
const listeners = new Set();

function configuredSetting() {
  try {
    const runtime =
      typeof window !== "undefined" ? window.__FUTURE_AGI_CONFIG__ : undefined;
    const runtimeValue = String(runtime?.VITE_INSIGHTS_HUB ?? "").trim();
    const buildValue = String(import.meta.env.VITE_INSIGHTS_HUB ?? "").trim();
    const value = runtimeValue !== "" ? runtimeValue : buildValue;
    if (value === "") return true;
    return ON_VALUES.has(value.toLowerCase());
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

/** Synchronous read, for helpers that are not hooks. */
export function isInsightsHubEnabled() {
  if (override !== null) return override;
  return configuredSetting();
}

/** Test and preview seam. `null` restores the real setting. */
export function setInsightsHubOverride(value) {
  override = value === null || value === undefined ? null : Boolean(value);
  listeners.forEach((listener) => listener());
}

/** `{ enabled, ready }`. Always settles synchronously without waiting on PostHog. */
export function useInsightsHubFlag() {
  const enabled = useSyncExternalStore(subscribe, isInsightsHubEnabled);
  return { enabled, ready: true };
}

/** Hook form for entry points. */
export function useInsightsHubEnabled() {
  return useInsightsHubFlag().enabled;
}
