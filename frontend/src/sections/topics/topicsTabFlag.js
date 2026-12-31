import { useSyncExternalStore } from "react";

export const TOPICS_TAB_FLAG = "topicsTab";
export const TOPICS_TAB_FLAG_WAIT_MS = 4000;
const ON_VALUES = new Set(["on", "true", "1"]);

// Always on by default (Cloud and self-hosted), independent of PostHog.
// Runtime settings take precedence over build defaults; any non-empty falsy
// value (e.g. "off", "false", "0") turns the flag off as a kill switch.
export function createTopicsFlag(
  _name,
  envName,
  buildValue,
  _explicitOff = false,
) {
  let override = null;
  const listeners = new Set();

  function read() {
    if (override !== null) return override;
    try {
      const runtime = String(
        globalThis.window?.__FUTURE_AGI_CONFIG__?.[envName] ?? "",
      ).trim();
      const setting = runtime || String(buildValue() ?? "").trim();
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

  function useFlag() {
    const enabled = useSyncExternalStore(subscribe, read);
    return {
      enabled,
      ready: true,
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
