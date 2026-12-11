import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const ph = vi.hoisted(() => ({
  __loaded: false,
  handlers: new Set<() => void>(),
  isFeatureEnabled: vi.fn(),
  onFeatureFlags: vi.fn(),
}));
vi.mock("posthog-js", () => ({ default: ph }));

import {
  SKILL_TRACES_FLAG,
  isSkillTracesEnabled,
  setSkillTracesOverride,
  useSkillTracesEnabled,
} from "./skillTracesFlag";

type RuntimeWindow = Window & {
  __FUTURE_AGI_CONFIG__?: Record<string, unknown>;
};

const runtimeWindow = () => window as RuntimeWindow;

beforeEach(() => {
  ph.__loaded = false;
  ph.handlers.clear();
  ph.isFeatureEnabled.mockReset().mockReturnValue(undefined);
  ph.onFeatureFlags.mockReset().mockImplementation((callback: () => void) => {
    ph.handlers.add(callback);
    return () => ph.handlers.delete(callback);
  });
});

afterEach(() => {
  delete runtimeWindow().__FUTURE_AGI_CONFIG__;
  setSkillTracesOverride(null);
  vi.unstubAllEnvs();
});

describe("skillTraces flag", () => {
  it("is off without runtime config, build setting, or PostHog", () => {
    expect(isSkillTracesEnabled()).toBe(false);
  });

  it.each(["on", "true", "1", " ON "])(
    "is on when the build sets %j",
    (value) => {
      vi.stubEnv("VITE_SKILL_TRACES", value);
      expect(isSkillTracesEnabled()).toBe(true);
    },
  );

  it.each(["off", "", "no"])("stays off when the build sets %j", (value) => {
    vi.stubEnv("VITE_SKILL_TRACES", value);
    expect(isSkillTracesEnabled()).toBe(false);
  });

  it.each(["on", "true", "1", " ON "])(
    "turns on from runtime config %j even when the build sets off",
    (value) => {
      vi.stubEnv("VITE_SKILL_TRACES", "off");
      runtimeWindow().__FUTURE_AGI_CONFIG__ = { VITE_SKILL_TRACES: value };
      expect(isSkillTracesEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "lets non-empty falsy runtime config %j override a build-time on",
    (value) => {
      vi.stubEnv("VITE_SKILL_TRACES", "on");
      runtimeWindow().__FUTURE_AGI_CONFIG__ = { VITE_SKILL_TRACES: value };
      expect(isSkillTracesEnabled()).toBe(false);
    },
  );

  it.each(["", "   ", undefined, null])(
    "falls back to the build setting when runtime config is %j",
    (value) => {
      // docker-entrypoint.sh writes "" for a variable that is not set.
      vi.stubEnv("VITE_SKILL_TRACES", "on");
      runtimeWindow().__FUTURE_AGI_CONFIG__ = { VITE_SKILL_TRACES: value };
      expect(isSkillTracesEnabled()).toBe(true);
    },
  );

  it("lets the override win over runtime and build settings, and null restore them", () => {
    runtimeWindow().__FUTURE_AGI_CONFIG__ = { VITE_SKILL_TRACES: "on" };
    setSkillTracesOverride(false);
    expect(isSkillTracesEnabled()).toBe(false);
    setSkillTracesOverride(null);
    expect(isSkillTracesEnabled()).toBe(true);

    runtimeWindow().__FUTURE_AGI_CONFIG__ = { VITE_SKILL_TRACES: "off" };
    setSkillTracesOverride(true);
    expect(isSkillTracesEnabled()).toBe(true);
  });

  it("follows the PostHog flag once PostHog is running and treats errors as off", () => {
    ph.__loaded = true;
    ph.isFeatureEnabled.mockReturnValue(true);
    expect(isSkillTracesEnabled()).toBe(true);
    expect(ph.isFeatureEnabled).toHaveBeenCalledWith(SKILL_TRACES_FLAG);

    ph.isFeatureEnabled.mockReturnValue(false);
    expect(isSkillTracesEnabled()).toBe(false);

    ph.isFeatureEnabled.mockImplementation(() => {
      throw new Error("flags unavailable");
    });
    expect(isSkillTracesEnabled()).toBe(false);
  });

  it("reads runtime config in useSkillTracesEnabled and updates on override or PostHog delivery", () => {
    runtimeWindow().__FUTURE_AGI_CONFIG__ = { VITE_SKILL_TRACES: "on" };
    const { result, unmount } = renderHook(() => useSkillTracesEnabled());
    expect(result.current).toBe(true);

    act(() => setSkillTracesOverride(false));
    expect(result.current).toBe(false);

    act(() => {
      delete runtimeWindow().__FUTURE_AGI_CONFIG__;
      setSkillTracesOverride(null);
    });
    expect(result.current).toBe(false);
    unmount();

    ph.__loaded = true;
    ph.isFeatureEnabled.mockReturnValue(false);
    const posthogHook = renderHook(() => useSkillTracesEnabled());
    expect(posthogHook.result.current).toBe(false);

    ph.isFeatureEnabled.mockReturnValue(true);
    act(() => {
      ph.handlers.forEach((handler) => handler());
    });
    expect(posthogHook.result.current).toBe(true);
    posthogHook.unmount();
    expect(ph.handlers.size).toBe(0);
  });
});
