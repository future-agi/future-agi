import { act, renderHook } from "@testing-library/react";
import { beforeEach, afterEach, it, vi, expect } from "vitest";
import {
  clearOrganizationFlagsPending,
  markOrganizationFlagsPending,
} from "src/utils/PostHog/organizationFlags";
import { isTopicsLiveEnabled, useTopicsLiveEnabled } from "../topicsLiveFlag";
import { useTopicsTabFlag, TOPICS_TAB_FLAG_WAIT_MS } from "../topicsTabFlag";

const sdk = vi.hoisted(() => ({
  handlers: new Set(),
  flags: {},
  organization: null,
}));
vi.mock("posthog-js", () => ({
  default: {
    __loaded: true,
    getGroups: () => ({ organization: sdk.organization }),
    isFeatureEnabled: (key) => sdk.flags[key],
    onFeatureFlags: (listener) => {
      sdk.handlers.add(listener);
      listener();
      return () => sdk.handlers.delete(listener);
    },
  },
}));

beforeEach(() => {
  sdk.handlers.clear();
  sdk.organization = "org-1";
  sdk.flags = {
    topicsTab: true,
    topicsExplore: true,
    topicsLive: true,
    insightsHub: false,
  };
  for (const key of [
    "VITE_TOPICS_TAB",
    "VITE_TOPICS_EXPLORE",
    "VITE_TOPICS_LIVE",
  ])
    vi.stubEnv(key, "");
});
afterEach(() => {
  clearOrganizationFlagsPending();
  delete window.__FUTURE_AGI_CONFIG__;
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

it("admits a Topics-only organization and respects the live kill switch", () => {
  expect(isTopicsLiveEnabled()).toBe(true);
  window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_LIVE: "off" };
  expect(isTopicsLiveEnabled()).toBe(false);
  window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_LIVE: "on" };
  sdk.flags.topicsExplore = false;
  expect(isTopicsLiveEnabled()).toBe(false);
  sdk.flags.topicsExplore = true;
  sdk.flags.topicsTab = false;
  expect(isTopicsLiveEnabled()).toBe(false);
});

// frontend/Dockerfile builds every image with VITE_TOPICS_LIVE=off.
it("lets the rollout turn live Topics on in an image built with its default", () => {
  vi.stubEnv("VITE_TOPICS_LIVE", "off");
  expect(isTopicsLiveEnabled()).toBe(true);
  window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_LIVE: "" };
  expect(isTopicsLiveEnabled()).toBe(true);
  sdk.flags.topicsLive = false;
  expect(isTopicsLiveEnabled()).toBe(false);
  sdk.flags.topicsLive = true;
  window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_LIVE: "off" };
  expect(isTopicsLiveEnabled()).toBe(false);
});

it("pauses live reads and rechecks Topics while the organization changes", () => {
  const { result, unmount } = renderHook(() => ({
    topics: useTopicsTabFlag(),
    live: useTopicsLiveEnabled(),
  }));
  expect(result.current.live).toBe(true);
  sdk.organization = "org-2";
  act(() => markOrganizationFlagsPending());
  expect(result.current).toEqual({
    topics: { enabled: false, ready: false },
    live: false,
  });
  expect(isTopicsLiveEnabled()).toBe(false);
  sdk.flags = { topicsTab: false, topicsLive: true, topicsExplore: true };
  act(() => [...sdk.handlers].forEach((listener) => listener()));
  expect(result.current).toEqual({
    topics: { enabled: false, ready: true },
    live: false,
  });
  unmount();
  expect(sdk.handlers.size).toBe(0);
});

it("never opens a signed-out route from a cached Topics flag", () => {
  vi.useFakeTimers();
  sdk.organization = null;
  const { result } = renderHook(() => useTopicsTabFlag());
  expect(result.current).toEqual({ enabled: false, ready: false });
  act(() => {
    vi.advanceTimersByTime(TOPICS_TAB_FLAG_WAIT_MS);
  });
  expect(result.current).toEqual({ enabled: false, ready: true });
});
