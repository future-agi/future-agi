import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const ph = vi.hoisted(() => ({
  __loaded: true,
  isFeatureEnabled: vi.fn(),
  onFeatureFlags: vi.fn(),
  getGroups: vi.fn(),
}));
vi.mock("posthog-js", () => ({ default: ph }));

import { setTopicsTabOverride } from "../topicsTabFlag";
import {
  isTopicsExploreEnabled,
  setTopicsExploreOverride,
  useTopicsExploreFlag,
} from "../topicsExploreFlag";

beforeEach(() => {
  vi.stubEnv("VITE_INSIGHTS_HUB", "");
  vi.stubEnv("VITE_TOPICS_TAB", "");
  vi.stubEnv("VITE_TOPICS_EXPLORE", "");
  ph.isFeatureEnabled.mockReset().mockReturnValue(false);
  ph.onFeatureFlags.mockReset();
  ph.getGroups.mockReset().mockReturnValue({});
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  setTopicsTabOverride(null);
  setTopicsExploreOverride(null);
  vi.unstubAllEnvs();
});

describe("topicsExplore flag", () => {
  it("is on by default without any build setting, PostHog or override", () => {
    expect(isTopicsExploreEnabled()).toBe(true);
    expect(ph.isFeatureEnabled).not.toHaveBeenCalled();
  });

  it("is off when Topics is off", () => {
    setTopicsExploreOverride(true);
    setTopicsTabOverride(false);
    expect(isTopicsExploreEnabled()).toBe(false);
  });

  it.each(["on", "true", "1", " ON "])(
    "is on when the build sets %j (with Topics on)",
    (value) => {
      vi.stubEnv("VITE_TOPICS_EXPLORE", value);
      expect(isTopicsExploreEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "turns off when the build sets %j",
    (value) => {
      vi.stubEnv("VITE_TOPICS_EXPLORE", value);
      expect(isTopicsExploreEnabled()).toBe(false);
    },
  );

  it.each(["on", "true", "1", " ON "])(
    "turns on from runtime config %j even when the build sets off",
    (value) => {
      vi.stubEnv("VITE_TOPICS_EXPLORE", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_EXPLORE: value };
      expect(isTopicsExploreEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "lets non-empty falsy runtime config %j override a build-time on",
    (value) => {
      vi.stubEnv("VITE_TOPICS_EXPLORE", "on");
      window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_EXPLORE: value };
      expect(isTopicsExploreEnabled()).toBe(false);
    },
  );

  it.each(["", "   ", undefined, null])(
    "falls back to the build setting when runtime config is %j",
    (value) => {
      // docker-entrypoint.sh writes "" for a variable that is not set.
      vi.stubEnv("VITE_TOPICS_EXPLORE", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_EXPLORE: value };
      expect(isTopicsExploreEnabled()).toBe(false);
    },
  );

  it("lets the override win over runtime config and null restore it", () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_EXPLORE: "on" };
    setTopicsExploreOverride(false);
    expect(isTopicsExploreEnabled()).toBe(false);
    setTopicsExploreOverride(null);
    expect(isTopicsExploreEnabled()).toBe(true);
  });

  it("ignores PostHog flags and errors", () => {
    ph.isFeatureEnabled.mockImplementation(() => {
      throw new Error("flags unavailable");
    });
    expect(isTopicsExploreEnabled()).toBe(true);
    expect(ph.isFeatureEnabled).not.toHaveBeenCalled();
  });
});

describe("useTopicsExploreFlag", () => {
  it("is on and ready immediately by default without waiting on PostHog", () => {
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: true, ready: true });
    expect(ph.onFeatureFlags).not.toHaveBeenCalled();
  });

  it("is off and ready when a parent flag is off, whatever this flag says", () => {
    setTopicsTabOverride(false);
    setTopicsExploreOverride(true);
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: false, ready: true });
  });

  it("follows the override after it mounts", () => {
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current.enabled).toBe(true);
    act(() => setTopicsExploreOverride(false));
    expect(result.current.enabled).toBe(false);
    act(() => setTopicsExploreOverride(true));
    expect(result.current.enabled).toBe(true);
  });
});
