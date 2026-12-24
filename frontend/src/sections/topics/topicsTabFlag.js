import { useEffect, useState, useSyncExternalStore } from "react";
import posthog from "posthog-js";
import {
  currentOrganizationGroup,
  organizationFlagsPending,
  subscribeOrganizationFlagsPending,
} from "src/utils/PostHog/organizationFlags";

export const TOPICS_TAB_FLAG = "topicsTab";
export const TOPICS_TAB_FLAG_WAIT_MS = 4000;
const ON_VALUES = new Set(["on", "true", "1"]);

// Runtime settings take precedence over build defaults. A hosted rollout
// can also be enabled per organization. Live processing has an explicit
// deployment-wide off switch, even if the remote rollout is enabled.
export function createTopicsFlag(
  name,
  envName,
  buildValue,
  explicitOff = false,
) {
  let override = null;
  const listeners = new Set();

  // null means the signed-in organization's answer is still outstanding.
  function read() {
    if (override !== null) return override;
    try {
      const runtime = String(
        globalThis.window?.__FUTURE_AGI_CONFIG__?.[envName] ?? "",
      ).trim();
      const setting = runtime || String(buildValue() ?? "").trim();
      if (ON_VALUES.has(setting.toLowerCase())) return true;
      // Only the running container's own "off" is a switch: the image is
      // built with "off" as its default, which rules nothing out.
      if ((explicitOff && runtime) || !posthog?.__loaded) return false;
      // During a switch the SDK replays the previous organization's flags.
      if (organizationFlagsPending() || !currentOrganizationGroup())
        return null;
      return posthog.isFeatureEnabled(name) ?? null;
    } catch {
      return false;
    }
  }

  function subscribe(listener) {
    listeners.add(listener);
    let stop;
    try {
      if (posthog?.__loaded) stop = posthog.onFeatureFlags(listener);
    } catch {
      // Deployment configuration still works when analytics is unavailable.
    }
    return () => {
      listeners.delete(listener);
      if (typeof stop === "function") stop();
    };
  }

  function useFlag() {
    const pending = useSyncExternalStore(
      subscribeOrganizationFlagsPending,
      organizationFlagsPending,
    );
    const value = useSyncExternalStore(subscribe, read);
    const [expired, setExpired] = useState(null);
    // Start a fresh wait if the user signs in after a previous timeout.
    useEffect(() => {
      setExpired(null);
      if (value !== null) return undefined;
      const timer = setTimeout(
        () => setExpired(pending),
        TOPICS_TAB_FLAG_WAIT_MS,
      );
      return () => clearTimeout(timer);
    }, [pending, value]);
    return {
      enabled: value === true,
      ready: value !== null || expired === pending,
    };
  }

  return {
    useFlag,
    isEnabled: () => read() === true,
    setOverride(value) {
      override = value == null ? null : Boolean(value);
      listeners.forEach((listener) => listener());
    },
  };
}

const tab = createTopicsFlag(
  TOPICS_TAB_FLAG,
  "VITE_TOPICS_TAB",
  () => import.meta.env.VITE_TOPICS_TAB,
);

export const isTopicsTabEnabled = tab.isEnabled;
export const setTopicsTabOverride = tab.setOverride;
export const useTopicsTabFlag = tab.useFlag;

export function useTopicsTabEnabled() {
  return useTopicsTabFlag().enabled;
}
