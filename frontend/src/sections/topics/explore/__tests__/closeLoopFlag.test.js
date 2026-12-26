import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import {
  isTopicsCloseLoopEnabled,
  setTopicsCloseLoopOverride,
  useTopicsCloseLoopEnabled,
} from "../closeLoopFlag";

afterEach(() => {
  setTopicsCloseLoopOverride(null);
  setTopicsTabOverride(null);
  vi.unstubAllEnvs();
});

describe("topicsCloseLoop flag", () => {
  it("is off without the build setting, PostHog or an override", () => {
    setTopicsTabOverride(true);
    expect(isTopicsCloseLoopEnabled()).toBe(false);
  });

  it("is on with VITE_TOPICS_CLOSE_LOOP=on and the Topics flag on", () => {
    vi.stubEnv("VITE_TOPICS_CLOSE_LOOP", "on");
    vi.stubEnv("VITE_TOPICS_TAB", "on");
    expect(isTopicsCloseLoopEnabled()).toBe(true);
  });

  it("is on with the runtime setting written at container start", () => {
    setTopicsTabOverride(true);
    window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_CLOSE_LOOP: "on" };
    try {
      expect(isTopicsCloseLoopEnabled()).toBe(true);
    } finally {
      delete window.__FUTURE_AGI_CONFIG__;
    }
  });

  it("stays off while the Topics flag is off", () => {
    vi.stubEnv("VITE_TOPICS_CLOSE_LOOP", "on");
    expect(isTopicsCloseLoopEnabled()).toBe(false);
    setTopicsCloseLoopOverride(true);
    setTopicsTabOverride(false);
    expect(isTopicsCloseLoopEnabled()).toBe(false);
  });

  it("follows the override, and the real setting after it is cleared", () => {
    setTopicsTabOverride(true);
    setTopicsCloseLoopOverride(true);
    expect(isTopicsCloseLoopEnabled()).toBe(true);
    setTopicsCloseLoopOverride(null);
    expect(isTopicsCloseLoopEnabled()).toBe(false);
  });

  it("re-renders the hook when either flag changes", () => {
    const { result } = renderHook(() => useTopicsCloseLoopEnabled());
    expect(result.current).toBe(false);
    act(() => setTopicsCloseLoopOverride(true));
    expect(result.current).toBe(false);
    act(() => setTopicsTabOverride(true));
    expect(result.current).toBe(true);
    act(() => setTopicsCloseLoopOverride(false));
    expect(result.current).toBe(false);
  });
});
