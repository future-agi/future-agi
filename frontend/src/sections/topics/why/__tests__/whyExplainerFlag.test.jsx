import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const ph = vi.hoisted(() => ({
  __loaded: false,
  flagsLoaded: false,
  handlers: new Set(),
  flags: {},
  isFeatureEnabled: vi.fn(),
  onFeatureFlags: vi.fn(),
  getGroups: vi.fn(),
}));
vi.mock("posthog-js", () => ({ default: ph }));

import { setTopicsTabOverride } from "../../topicsTabFlag";
import {
  WHY_EXPLAINER_FLAG,
  WHY_EXPLAINER_FLAG_WAIT_MS,
  isWhyExplainerEnabled,
  setWhyExplainerOverride,
  useWhyExplainerFlag,
  useWhyExplainerRoute,
} from "../whyExplainerFlag";
import {
  clearOrganizationFlagsPending,
  markOrganizationFlagsPending,
} from "src/utils/PostHog/organizationFlags";

const deliverFlags = () => {
  ph.flagsLoaded = true;
  [...ph.handlers].forEach((handler) => handler());
};

beforeEach(() => {
  vi.stubEnv("VITE_INSIGHTS_HUB", "off");
  vi.stubEnv("VITE_TOPICS_TAB", "");
  vi.stubEnv("VITE_WHY_EXPLAINER", "");
  clearOrganizationFlagsPending();
  ph.__loaded = false;
  ph.flagsLoaded = false;
  ph.handlers.clear();
  ph.flags = {};
  ph.isFeatureEnabled.mockReset().mockImplementation((name) => ph.flags[name]);
  ph.getGroups.mockReset().mockReturnValue({});
  ph.onFeatureFlags.mockReset().mockImplementation((callback) => {
    ph.handlers.add(callback);
    if (ph.flagsLoaded) callback();
    return () => ph.handlers.delete(callback);
  });
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

describe("whyExplainer flag", () => {
  it("is off without the build setting or PostHog", () => {
    expect(isWhyExplainerEnabled()).toBe(false);
  });

  it("needs Topics on as well", () => {
    vi.stubEnv("VITE_WHY_EXPLAINER", "on");
    expect(isWhyExplainerEnabled()).toBe(false);
    vi.stubEnv("VITE_TOPICS_TAB", "on");
    expect(isWhyExplainerEnabled()).toBe(true);
  });

  it.each(["on", "true", "1", " ON "])(
    "is on when the build sets %j (with Topics on)",
    (value) => {
      setTopicsTabOverride(true);
      vi.stubEnv("VITE_WHY_EXPLAINER", value);
      expect(isWhyExplainerEnabled()).toBe(true);
    },
  );

  it.each(["off", "", "no"])("stays off when the build sets %j", (value) => {
    setTopicsTabOverride(true);
    vi.stubEnv("VITE_WHY_EXPLAINER", value);
    expect(isWhyExplainerEnabled()).toBe(false);
  });

  it.each(["on", "true", "1", " ON "])(
    "turns on from runtime config %j even when the build sets off (with Topics on)",
    (value) => {
      setTopicsTabOverride(true);
      vi.stubEnv("VITE_WHY_EXPLAINER", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_WHY_EXPLAINER: value };
      expect(isWhyExplainerEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "lets non-empty falsy runtime config %j override a build-time on",
    (value) => {
      setTopicsTabOverride(true);
      vi.stubEnv("VITE_WHY_EXPLAINER", "on");
      window.__FUTURE_AGI_CONFIG__ = { VITE_WHY_EXPLAINER: value };
      expect(isWhyExplainerEnabled()).toBe(false);
    },
  );

  it.each(["", "   ", undefined, null])(
    "falls back to the build setting when runtime config is %j",
    (value) => {
      // docker-entrypoint.sh writes "" for a variable that is not set.
      setTopicsTabOverride(true);
      vi.stubEnv("VITE_WHY_EXPLAINER", "on");
      window.__FUTURE_AGI_CONFIG__ = { VITE_WHY_EXPLAINER: value };
      expect(isWhyExplainerEnabled()).toBe(true);
    },
  );

  it("needs Topics on when runtime config turns it on", () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_WHY_EXPLAINER: "on" };
    expect(isWhyExplainerEnabled()).toBe(false);
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_TOPICS_TAB: "on",
      VITE_WHY_EXPLAINER: "on",
    };
    expect(isWhyExplainerEnabled()).toBe(true);
  });

  it("lets the override win over runtime config and null restore it", () => {
    setTopicsTabOverride(true);
    window.__FUTURE_AGI_CONFIG__ = { VITE_WHY_EXPLAINER: "on" };
    setWhyExplainerOverride(false);
    expect(isWhyExplainerEnabled()).toBe(false);
    setWhyExplainerOverride(null);
    expect(isWhyExplainerEnabled()).toBe(true);
  });

  it("follows the PostHog flags once PostHog is running", () => {
    ph.__loaded = true;
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.flags = { topicsTab: true, [WHY_EXPLAINER_FLAG]: true };
    expect(isWhyExplainerEnabled()).toBe(true);
    ph.flags = { topicsTab: false, [WHY_EXPLAINER_FLAG]: true };
    expect(isWhyExplainerEnabled()).toBe(false);
    ph.flags = { topicsTab: true, [WHY_EXPLAINER_FLAG]: false };
    expect(isWhyExplainerEnabled()).toBe(false);
  });

  it("lets the override win both ways, and null restore the real setting", () => {
    setTopicsTabOverride(true);
    vi.stubEnv("VITE_WHY_EXPLAINER", "on");
    setWhyExplainerOverride(false);
    expect(isWhyExplainerEnabled()).toBe(false);
    setWhyExplainerOverride(null);
    expect(isWhyExplainerEnabled()).toBe(true);
    vi.stubEnv("VITE_WHY_EXPLAINER", "off");
    setWhyExplainerOverride(true);
    expect(isWhyExplainerEnabled()).toBe(true);
  });

  it("treats a PostHog error as off", () => {
    setTopicsTabOverride(true);
    ph.__loaded = true;
    ph.isFeatureEnabled.mockImplementation(() => {
      throw new Error("flags unavailable");
    });
    expect(isWhyExplainerEnabled()).toBe(false);
  });
});

describe("the explainer route", () => {
  it("is not registered when the flag is known to be off", () => {
    const { result } = renderHook(() => useWhyExplainerRoute());
    expect(result.current).toBe(false);
  });

  it("is registered when both flags are on", () => {
    setTopicsTabOverride(true);
    setWhyExplainerOverride(true);
    const { result } = renderHook(() => useWhyExplainerRoute());
    expect(result.current).toBe(true);
  });

  it("is registered at once when runtime config turns both flags on", () => {
    ph.__loaded = true;
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_TOPICS_TAB: "on",
      VITE_WHY_EXPLAINER: "on",
    };
    const flag = renderHook(() => useWhyExplainerFlag());
    expect(flag.result.current).toEqual({ enabled: true, ready: true });
    const { result } = renderHook(() => useWhyExplainerRoute());
    expect(result.current).toBe(true);
  });

  it("is not registered when Topics is off, whatever this flag says", () => {
    setTopicsTabOverride(false);
    setWhyExplainerOverride(true);
    const { result } = renderHook(() => useWhyExplainerRoute());
    expect(result.current).toBe(false);
    const flag = renderHook(() => useWhyExplainerFlag());
    expect(flag.result.current).toEqual({ enabled: false, ready: true });
  });

  it("stays registered while the organization's flags are on their way, then goes", () => {
    ph.__loaded = true;
    const { result } = renderHook(() => useWhyExplainerRoute());
    expect(result.current).toBe(true);
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.flags = { topicsTab: true, [WHY_EXPLAINER_FLAG]: false };
    act(() => deliverFlags());
    expect(result.current).toBe(false);
  });

  it("keeps the route when the organization's flags arrive on", () => {
    ph.__loaded = true;
    const { result } = renderHook(() => useWhyExplainerRoute());
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.flags = { topicsTab: true, [WHY_EXPLAINER_FLAG]: true };
    act(() => deliverFlags());
    expect(result.current).toBe(true);
  });

  it("stops waiting after the time limit", () => {
    vi.useFakeTimers();
    ph.__loaded = true;
    const { result } = renderHook(() => useWhyExplainerRoute());
    expect(result.current).toBe(true);
    act(() => {
      vi.advanceTimersByTime(WHY_EXPLAINER_FLAG_WAIT_MS);
    });
    expect(result.current).toBe(false);
  });

  // The Router's hook settled on the login page; a sign-in then switches the
  // organization while the Router stays mounted.
  it.each([
    ["keeps it when they arrive on", true],
    ["drops it when they arrive off", false],
  ])(
    "holds the route again after sign-in until that organization's flags arrive, and %s",
    (_label, on) => {
      vi.useFakeTimers();
      ph.__loaded = true;
      const { result } = renderHook(() => useWhyExplainerRoute());
      act(() => {
        vi.advanceTimersByTime(WHY_EXPLAINER_FLAG_WAIT_MS);
      });
      expect(result.current).toBe(false);

      ph.getGroups.mockReturnValue({ organization: "org-1" });
      act(() => markOrganizationFlagsPending());
      expect(result.current).toBe(true);

      ph.flags = { topicsTab: on, [WHY_EXPLAINER_FLAG]: on };
      act(() => deliverFlags());
      expect(result.current).toBe(on);
    },
  );

  it("has the route in the same render that the flags turn it on", () => {
    vi.useFakeTimers();
    ph.__loaded = true;
    const { result, rerender } = renderHook(() => useWhyExplainerRoute());
    act(() => {
      vi.advanceTimersByTime(WHY_EXPLAINER_FLAG_WAIT_MS);
    });
    expect(result.current).toBe(false);
    // PostHog holds the new answer; no flags callback has reached the hooks.
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.flags = { topicsTab: true, [WHY_EXPLAINER_FLAG]: true };
    rerender();
    expect(result.current).toBe(true);
  });
});
