import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import {
  isTopicsCloseLoopEnabled,
  setTopicsCloseLoopOverride,
  useTopicsCloseLoopEnabled,
} from "../closeLoopFlag";

beforeEach(() => {
  vi.stubEnv("VITE_TOPICS_TAB", "");
  vi.stubEnv("VITE_TOPICS_CLOSE_LOOP", "");
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  setTopicsCloseLoopOverride(null);
  setTopicsTabOverride(null);
  vi.unstubAllEnvs();
});

describe("topicsCloseLoop flag", () => {
  it("is on by default without any build setting, PostHog or override", () => {
    expect(isTopicsCloseLoopEnabled()).toBe(true);
  });

  it("turns off with VITE_TOPICS_CLOSE_LOOP=off", () => {
    vi.stubEnv("VITE_TOPICS_CLOSE_LOOP", "off");
    expect(isTopicsCloseLoopEnabled()).toBe(false);
  });

  it("respects the runtime setting written at container start", () => {
    vi.stubEnv("VITE_TOPICS_CLOSE_LOOP", "off");
    window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_CLOSE_LOOP: "on" };
    expect(isTopicsCloseLoopEnabled()).toBe(true);
    window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_CLOSE_LOOP: "off" };
    expect(isTopicsCloseLoopEnabled()).toBe(false);
  });

  it("stays off while the Topics flag is off", () => {
    vi.stubEnv("VITE_TOPICS_CLOSE_LOOP", "on");
    vi.stubEnv("VITE_TOPICS_TAB", "off");
    expect(isTopicsCloseLoopEnabled()).toBe(false);
    setTopicsCloseLoopOverride(true);
    setTopicsTabOverride(false);
    expect(isTopicsCloseLoopEnabled()).toBe(false);
  });

  it("follows the override, and the default on after it is cleared", () => {
    setTopicsCloseLoopOverride(false);
    expect(isTopicsCloseLoopEnabled()).toBe(false);
    setTopicsCloseLoopOverride(null);
    expect(isTopicsCloseLoopEnabled()).toBe(true);
  });

  it("re-renders the hook when either flag changes", () => {
    const { result } = renderHook(() => useTopicsCloseLoopEnabled());
    expect(result.current).toBe(true);
    act(() => setTopicsTabOverride(false));
    expect(result.current).toBe(false);
    act(() => setTopicsTabOverride(true));
    expect(result.current).toBe(true);
    act(() => setTopicsCloseLoopOverride(false));
    expect(result.current).toBe(false);
  });
});
