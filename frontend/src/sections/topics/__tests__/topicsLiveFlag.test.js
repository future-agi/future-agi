import { act, renderHook } from "@testing-library/react";
import { beforeEach, afterEach, it, vi, expect } from "vitest";
import {
  isTopicsLiveEnabled,
  setTopicsLiveOverride,
  useTopicsLiveEnabled,
} from "../topicsLiveFlag";
import { setTopicsExploreOverride } from "../topicsExploreFlag";
import { setTopicsTabOverride, useTopicsTabFlag } from "../topicsTabFlag";

const sdk = vi.hoisted(() => ({
  isFeatureEnabled: vi.fn(() => false),
  onFeatureFlags: vi.fn(),
}));
vi.mock("posthog-js", () => ({
  default: {
    __loaded: true,
    getGroups: () => ({}),
    isFeatureEnabled: sdk.isFeatureEnabled,
    onFeatureFlags: sdk.onFeatureFlags,
  },
}));

beforeEach(() => {
  sdk.isFeatureEnabled.mockReset().mockReturnValue(false);
  sdk.onFeatureFlags.mockReset();
  for (const key of [
    "VITE_TOPICS_TAB",
    "VITE_TOPICS_EXPLORE",
    "VITE_TOPICS_LIVE",
  ])
    vi.stubEnv(key, "");
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  setTopicsTabOverride(null);
  setTopicsExploreOverride(null);
  setTopicsLiveOverride(null);
  vi.unstubAllEnvs();
});

it("is on by default regardless of PostHog and respects explicit kill switches", () => {
  expect(isTopicsLiveEnabled()).toBe(true);
  expect(sdk.isFeatureEnabled).not.toHaveBeenCalled();

  window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_LIVE: "off" };
  expect(isTopicsLiveEnabled()).toBe(false);

  window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_LIVE: "on" };
  setTopicsExploreOverride(false);
  expect(isTopicsLiveEnabled()).toBe(false);

  setTopicsExploreOverride(true);
  setTopicsTabOverride(false);
  expect(isTopicsLiveEnabled()).toBe(false);
});

it("respects build-time off unless runtime config turns it on", () => {
  vi.stubEnv("VITE_TOPICS_LIVE", "off");
  expect(isTopicsLiveEnabled()).toBe(false);
  window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_LIVE: "" };
  expect(isTopicsLiveEnabled()).toBe(false);
  window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_LIVE: "on" };
  expect(isTopicsLiveEnabled()).toBe(true);
  window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_LIVE: "off" };
  expect(isTopicsLiveEnabled()).toBe(false);
});

it("settles synchronously and follows overrides without PostHog subscriptions", () => {
  const { result } = renderHook(() => ({
    topics: useTopicsTabFlag(),
    live: useTopicsLiveEnabled(),
  }));
  expect(result.current).toEqual({
    topics: { enabled: true, ready: true },
    live: true,
  });
  expect(sdk.onFeatureFlags).not.toHaveBeenCalled();

  act(() => setTopicsLiveOverride(false));
  expect(result.current.live).toBe(false);

  act(() => setTopicsLiveOverride(null));
  expect(result.current.live).toBe(true);
});
