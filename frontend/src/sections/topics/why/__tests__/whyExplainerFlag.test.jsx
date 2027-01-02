import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const ph = vi.hoisted(() => ({
  __loaded: true,
  isFeatureEnabled: vi.fn(),
  onFeatureFlags: vi.fn(),
  getGroups: vi.fn(),
}));
vi.mock("posthog-js", () => ({ default: ph }));

import { setTopicsTabOverride } from "../../topicsTabFlag";
import {
  isWhyExplainerEnabled,
  setWhyExplainerOverride,
  useWhyExplainerFlag,
  useWhyExplainerRoute,
} from "../whyExplainerFlag";

beforeEach(() => {
  vi.stubEnv("VITE_INSIGHTS_HUB", "");
  vi.stubEnv("VITE_TOPICS_TAB", "");
  vi.stubEnv("VITE_WHY_EXPLAINER", "");
  ph.isFeatureEnabled.mockReset().mockReturnValue(false);
  ph.onFeatureFlags.mockReset();
  ph.getGroups.mockReset().mockReturnValue({});
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
  vi.unstubAllEnvs();
});

describe("whyExplainer flag", () => {
  it("is on by default without any build setting or PostHog", () => {
    expect(isWhyExplainerEnabled()).toBe(true);
    expect(ph.isFeatureEnabled).not.toHaveBeenCalled();
  });

  it("needs Topics on as well", () => {
    vi.stubEnv("VITE_TOPICS_TAB", "off");
    expect(isWhyExplainerEnabled()).toBe(false);
    vi.stubEnv("VITE_TOPICS_TAB", "on");
    expect(isWhyExplainerEnabled()).toBe(true);
  });

  it.each(["on", "true", "1", " ON "])(
    "is on when the build sets %j (with Topics on)",
    (value) => {
      vi.stubEnv("VITE_WHY_EXPLAINER", value);
      expect(isWhyExplainerEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "turns off when the build sets %j",
    (value) => {
      vi.stubEnv("VITE_WHY_EXPLAINER", value);
      expect(isWhyExplainerEnabled()).toBe(false);
    },
  );

  it.each(["on", "true", "1", " ON "])(
    "turns on from runtime config %j even when the build sets off",
    (value) => {
      vi.stubEnv("VITE_WHY_EXPLAINER", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_WHY_EXPLAINER: value };
      expect(isWhyExplainerEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "lets non-empty falsy runtime config %j override a build-time on",
    (value) => {
      vi.stubEnv("VITE_WHY_EXPLAINER", "on");
      window.__FUTURE_AGI_CONFIG__ = { VITE_WHY_EXPLAINER: value };
      expect(isWhyExplainerEnabled()).toBe(false);
    },
  );

  it.each(["", "   ", undefined, null])(
    "falls back to the build setting when runtime config is %j",
    (value) => {
      // docker-entrypoint.sh writes "" for a variable that is not set.
      vi.stubEnv("VITE_WHY_EXPLAINER", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_WHY_EXPLAINER: value };
      expect(isWhyExplainerEnabled()).toBe(false);
    },
  );

  it("lets the override win over runtime config and null restore it", () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_WHY_EXPLAINER: "on" };
    setWhyExplainerOverride(false);
    expect(isWhyExplainerEnabled()).toBe(false);
    setWhyExplainerOverride(null);
    expect(isWhyExplainerEnabled()).toBe(true);
  });

  it("ignores PostHog flags and errors", () => {
    ph.isFeatureEnabled.mockImplementation(() => {
      throw new Error("flags unavailable");
    });
    expect(isWhyExplainerEnabled()).toBe(true);
    expect(ph.isFeatureEnabled).not.toHaveBeenCalled();
  });
});

describe("the explainer route", () => {
  it("is registered by default without waiting on PostHog", () => {
    const flag = renderHook(() => useWhyExplainerFlag());
    expect(flag.result.current).toEqual({ enabled: true, ready: true });
    const { result } = renderHook(() => useWhyExplainerRoute());
    expect(result.current).toBe(true);
    expect(ph.onFeatureFlags).not.toHaveBeenCalled();
  });

  it("is not registered when turned off via override or runtime config", () => {
    setWhyExplainerOverride(false);
    const { result } = renderHook(() => useWhyExplainerRoute());
    expect(result.current).toBe(false);
    act(() => setWhyExplainerOverride(true));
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
});
