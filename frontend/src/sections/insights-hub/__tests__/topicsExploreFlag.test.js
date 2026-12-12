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

import { setInsightsHubOverride } from "../insightsHubFlag";
import { setTopicsTabOverride } from "../topicsTabFlag";
import {
  TOPICS_EXPLORE_FLAG,
  TOPICS_EXPLORE_FLAG_WAIT_MS,
  isTopicsExploreEnabled,
  setTopicsExploreOverride,
  useTopicsExploreFlag,
} from "../topicsExploreFlag";
import {
  clearOrganizationFlagsPending,
  markOrganizationFlagsPending,
  organizationFlagsPending,
} from "src/utils/PostHog/organizationFlags";

const deliverFlags = () => {
  ph.flagsLoaded = true;
  [...ph.handlers].forEach((handler) => handler());
};

const parentsOn = () => {
  setInsightsHubOverride(true);
  setTopicsTabOverride(true);
};

// What sign-in does when it switches the organization: PostHog still holds
// the previous identity's answer, and the new one is owed.
const switchOrganization = (organization) => {
  ph.getGroups.mockReturnValue({ organization });
  markOrganizationFlagsPending();
};

beforeEach(() => {
  // A developer's own build settings must not leak into these cases.
  vi.stubEnv("VITE_INSIGHTS_HUB", "");
  vi.stubEnv("VITE_TOPICS_TAB", "");
  vi.stubEnv("VITE_TOPICS_EXPLORE", "");
  clearOrganizationFlagsPending();
  ph.__loaded = false;
  ph.flagsLoaded = false;
  ph.handlers.clear();
  ph.flags = {};
  ph.isFeatureEnabled
    .mockReset()
    .mockImplementation((name) => ph.flags[name]);
  ph.getGroups.mockReset().mockReturnValue({});
  ph.onFeatureFlags.mockReset().mockImplementation((callback) => {
    ph.handlers.add(callback);
    if (ph.flagsLoaded) callback();
    return () => ph.handlers.delete(callback);
  });
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  setInsightsHubOverride(null);
  setTopicsTabOverride(null);
  setTopicsExploreOverride(null);
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

describe("topicsExplore flag", () => {
  it("is off without the build setting, PostHog or an override", () => {
    expect(isTopicsExploreEnabled()).toBe(false);
    parentsOn();
    expect(isTopicsExploreEnabled()).toBe(false);
  });

  it("needs both the insightsHub and topicsTab flags on", () => {
    vi.stubEnv("VITE_TOPICS_EXPLORE", "on");
    expect(isTopicsExploreEnabled()).toBe(false);
    vi.stubEnv("VITE_INSIGHTS_HUB", "on");
    expect(isTopicsExploreEnabled()).toBe(false);
    vi.stubEnv("VITE_TOPICS_TAB", "on");
    expect(isTopicsExploreEnabled()).toBe(true);
  });

  it.each([
    ["insightsHub", setInsightsHubOverride],
    ["topicsTab", setTopicsTabOverride],
  ])("is off when %s alone is off", (_name, setParentOff) => {
    parentsOn();
    setTopicsExploreOverride(true);
    setParentOff(false);
    expect(isTopicsExploreEnabled()).toBe(false);
  });

  it.each(["on", "true", "1", " ON "])(
    "is on when the build sets %j (with both parent flags on)",
    (value) => {
      parentsOn();
      vi.stubEnv("VITE_TOPICS_EXPLORE", value);
      expect(isTopicsExploreEnabled()).toBe(true);
    },
  );

  it.each(["off", "", "no"])("stays off when the build sets %j", (value) => {
    parentsOn();
    vi.stubEnv("VITE_TOPICS_EXPLORE", value);
    expect(isTopicsExploreEnabled()).toBe(false);
  });

  it.each(["on", "true", "1", " ON "])(
    "turns on from runtime config %j even when the build sets off",
    (value) => {
      parentsOn();
      vi.stubEnv("VITE_TOPICS_EXPLORE", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_EXPLORE: value };
      expect(isTopicsExploreEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "lets non-empty falsy runtime config %j override a build-time on",
    (value) => {
      parentsOn();
      vi.stubEnv("VITE_TOPICS_EXPLORE", "on");
      window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_EXPLORE: value };
      expect(isTopicsExploreEnabled()).toBe(false);
    },
  );

  it.each(["", "   ", undefined, null])(
    "falls back to the build setting when runtime config is %j",
    (value) => {
      // docker-entrypoint.sh writes "" for a variable that is not set.
      parentsOn();
      vi.stubEnv("VITE_TOPICS_EXPLORE", "on");
      window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_EXPLORE: value };
      expect(isTopicsExploreEnabled()).toBe(true);
    },
  );

  it("lets the override win over runtime config and null restore it", () => {
    parentsOn();
    window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_EXPLORE: "on" };
    setTopicsExploreOverride(false);
    expect(isTopicsExploreEnabled()).toBe(false);
    setTopicsExploreOverride(null);
    expect(isTopicsExploreEnabled()).toBe(true);
  });

  it("is on when runtime config turns all three flags on", () => {
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_INSIGHTS_HUB: "on",
      VITE_TOPICS_TAB: "on",
      VITE_TOPICS_EXPLORE: "on",
    };
    expect(isTopicsExploreEnabled()).toBe(true);
  });

  it("follows the PostHog flags once PostHog is running", () => {
    ph.__loaded = true;
    const flags = (hub, topics, explore) => ({
      insightsHub: hub,
      topicsTab: topics,
      topicsExplore: explore,
    });
    ph.flags = flags(true, true, true);
    expect(isTopicsExploreEnabled()).toBe(true);
    expect(ph.isFeatureEnabled).toHaveBeenCalledWith("topicsExplore");
    ph.flags = flags(true, false, true);
    expect(isTopicsExploreEnabled()).toBe(false);
    ph.flags = flags(false, true, true);
    expect(isTopicsExploreEnabled()).toBe(false);
    ph.flags = flags(true, true, false);
    expect(isTopicsExploreEnabled()).toBe(false);
  });

  it("lets the override win both ways, and null restore the real setting", () => {
    parentsOn();
    vi.stubEnv("VITE_TOPICS_EXPLORE", "on");
    setTopicsExploreOverride(false);
    expect(isTopicsExploreEnabled()).toBe(false);
    setTopicsExploreOverride(null);
    expect(isTopicsExploreEnabled()).toBe(true);
    vi.stubEnv("VITE_TOPICS_EXPLORE", "off");
    setTopicsExploreOverride(true);
    expect(isTopicsExploreEnabled()).toBe(true);
  });

  it("treats a PostHog error as off", () => {
    parentsOn();
    ph.__loaded = true;
    ph.isFeatureEnabled.mockImplementation(() => {
      throw new Error("flags unavailable");
    });
    expect(isTopicsExploreEnabled()).toBe(false);
  });

  it("ignores the previous organization's cached on until the new answer", () => {
    parentsOn();
    ph.__loaded = true;
    ph.flagsLoaded = true;
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.flags = { topicsExplore: true };
    expect(isTopicsExploreEnabled()).toBe(true);
    switchOrganization("org-2");
    expect(isTopicsExploreEnabled()).toBe(false);
    ph.flags = { topicsExplore: false };
    deliverFlags();
    expect(organizationFlagsPending()).toBe(false);
    expect(isTopicsExploreEnabled()).toBe(false);
  });

  it("keeps the build setting and the override while the answer is owed", () => {
    parentsOn();
    ph.__loaded = true;
    ph.flagsLoaded = true;
    switchOrganization("org-2");
    vi.stubEnv("VITE_TOPICS_EXPLORE", "on");
    expect(isTopicsExploreEnabled()).toBe(true);
    vi.stubEnv("VITE_TOPICS_EXPLORE", "");
    setTopicsExploreOverride(true);
    expect(isTopicsExploreEnabled()).toBe(true);
  });
});

describe("useTopicsExploreFlag", () => {
  it("is off and ready when the flag is known to be off", () => {
    parentsOn();
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: false, ready: true });
  });

  it("is on when all three flags are on", () => {
    parentsOn();
    setTopicsExploreOverride(true);
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: true, ready: true });
  });

  it("is off and ready when a parent flag is off, whatever this flag says", () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(false);
    setTopicsExploreOverride(true);
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: false, ready: true });
  });

  it("is on and ready at once when runtime config turns all three flags on", () => {
    ph.__loaded = true;
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_INSIGHTS_HUB: "on",
      VITE_TOPICS_TAB: "on",
      VITE_TOPICS_EXPLORE: "on",
    };
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: true, ready: true });
  });

  it("follows the override after it mounts", () => {
    parentsOn();
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current.enabled).toBe(false);
    act(() => setTopicsExploreOverride(true));
    expect(result.current.enabled).toBe(true);
  });

  it("waits for the organization's flags, then follows them", () => {
    parentsOn();
    ph.__loaded = true;
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: false, ready: false });
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.flags = { [TOPICS_EXPLORE_FLAG]: true };
    act(() => deliverFlags());
    expect(result.current).toEqual({ enabled: true, ready: true });
  });

  it("does not use the previous organization's cached on while it waits", () => {
    parentsOn();
    ph.__loaded = true;
    ph.flagsLoaded = true;
    ph.flags = { [TOPICS_EXPLORE_FLAG]: true };
    switchOrganization("org-2");
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: false, ready: false });
    ph.flags = { [TOPICS_EXPLORE_FLAG]: false };
    act(() => deliverFlags());
    expect(result.current).toEqual({ enabled: false, ready: true });
  });

  it("follows the new organization's answer when it mounted before the switch", () => {
    parentsOn();
    ph.__loaded = true;
    ph.flagsLoaded = true;
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.flags = { [TOPICS_EXPLORE_FLAG]: false };
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: false, ready: true });
    switchOrganization("org-2");
    ph.flags = { [TOPICS_EXPLORE_FLAG]: true };
    act(() => deliverFlags());
    expect(result.current).toEqual({ enabled: true, ready: true });
  });

  it("waits for topicsTab's answer when the build turns the hub on", () => {
    vi.stubEnv("VITE_INSIGHTS_HUB", "on");
    ph.__loaded = true;
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: false, ready: false });
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.flags = { topicsTab: true, [TOPICS_EXPLORE_FLAG]: true };
    act(() => deliverFlags());
    expect(result.current).toEqual({ enabled: true, ready: true });
  });

  it("is off and ready once the organization's answer has topicsTab off", () => {
    vi.stubEnv("VITE_INSIGHTS_HUB", "on");
    ph.__loaded = true;
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current.ready).toBe(false);
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.flags = { topicsTab: false, [TOPICS_EXPLORE_FLAG]: true };
    act(() => deliverFlags());
    expect(result.current).toEqual({ enabled: false, ready: true });
  });

  it("waits for the hub's answer even when this flag and topicsTab are on", () => {
    ph.__loaded = true;
    setTopicsTabOverride(true);
    setTopicsExploreOverride(true);
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current).toEqual({ enabled: false, ready: false });
  });

  it("stops waiting after the time limit", () => {
    vi.useFakeTimers();
    parentsOn();
    ph.__loaded = true;
    const { result } = renderHook(() => useTopicsExploreFlag());
    expect(result.current.ready).toBe(false);
    act(() => {
      vi.advanceTimersByTime(TOPICS_EXPLORE_FLAG_WAIT_MS);
    });
    expect(result.current).toEqual({ enabled: false, ready: true });
  });
});
