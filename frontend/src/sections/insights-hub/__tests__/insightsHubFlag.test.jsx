import React from "react";
import { act, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const ph = vi.hoisted(() => ({
  __loaded: false,
  // posthog-js state: whether it holds a flags answer, its subscribers, and
  // how many subscribers it called back during subscribe.
  flagsLoaded: false,
  handlers: new Set(),
  replays: 0,
  isFeatureEnabled: vi.fn(),
  onFeatureFlags: vi.fn(),
  getGroups: vi.fn(),
}));
vi.mock("posthog-js", () => ({ default: ph }));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div>loading hub</div>,
}));

import {
  INSIGHTS_HUB_FLAG,
  INSIGHTS_HUB_FLAG_WAIT_MS,
  isInsightsHubEnabled,
  setInsightsHubOverride,
} from "../insightsHubFlag";
import InsightsHubGate from "../InsightsHubGate";
import {
  clearOrganizationFlagsPending,
  markOrganizationFlagsPending,
  organizationFlagsPending,
} from "src/utils/PostHog/organizationFlags";

// PostHog delivers a flags answer to every subscriber.
const deliverFlags = () => {
  ph.flagsLoaded = true;
  [...ph.handlers].forEach((handler) => handler());
};

// What identifyPostHogUser does when sign-in switches the organization: set
// the group, then mark its flags as owed.
const signIn = (organization = "org-1") => {
  ph.getGroups.mockReturnValue({ organization });
  markOrganizationFlagsPending();
};

const renderGate = () =>
  render(
    <MemoryRouter initialEntries={["/dashboard/insights/p1/reports"]}>
      <Routes>
        <Route path="/dashboard/insights" element={<InsightsHubGate />}>
          <Route path="*" element={<div>hub content</div>} />
        </Route>
        <Route path="/dashboard/observe" element={<div>observe list</div>} />
      </Routes>
    </MemoryRouter>,
  );

beforeEach(() => {
  clearOrganizationFlagsPending();
  ph.__loaded = false;
  ph.flagsLoaded = false;
  ph.handlers.clear();
  ph.replays = 0;
  ph.isFeatureEnabled.mockReset().mockReturnValue(undefined);
  ph.getGroups.mockReset().mockReturnValue({});
  // As posthog-js 1.360.x: a new subscriber is called at once, inside
  // onFeatureFlags(), with the answer PostHog already holds.
  ph.onFeatureFlags.mockReset().mockImplementation((callback) => {
    ph.handlers.add(callback);
    if (ph.flagsLoaded) {
      ph.replays += 1;
      callback();
    }
    return () => ph.handlers.delete(callback);
  });
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  setInsightsHubOverride(null);
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

describe("insightsHub flag", () => {
  it("is off without the build setting or PostHog", () => {
    expect(isInsightsHubEnabled()).toBe(false);
  });

  it.each(["on", "true", "1", " ON "])(
    "is on when the build sets %j",
    (value) => {
      vi.stubEnv("VITE_INSIGHTS_HUB", value);
      expect(isInsightsHubEnabled()).toBe(true);
    },
  );

  it.each(["off", "", "no"])("stays off when the build sets %j", (value) => {
    vi.stubEnv("VITE_INSIGHTS_HUB", value);
    expect(isInsightsHubEnabled()).toBe(false);
  });

  it.each(["on", "true", "1", " ON "])(
    "turns on from runtime config %j even when the build sets off",
    (value) => {
      vi.stubEnv("VITE_INSIGHTS_HUB", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_INSIGHTS_HUB: value };
      expect(isInsightsHubEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "lets non-empty falsy runtime config %j override a build-time on",
    (value) => {
      vi.stubEnv("VITE_INSIGHTS_HUB", "on");
      window.__FUTURE_AGI_CONFIG__ = { VITE_INSIGHTS_HUB: value };
      expect(isInsightsHubEnabled()).toBe(false);
    },
  );

  it.each(["", "   ", undefined, null])(
    "falls back to the build setting when runtime config is %j",
    (value) => {
      // docker-entrypoint.sh writes "" for a variable that is not set.
      vi.stubEnv("VITE_INSIGHTS_HUB", "on");
      window.__FUTURE_AGI_CONFIG__ = { VITE_INSIGHTS_HUB: value };
      expect(isInsightsHubEnabled()).toBe(true);
    },
  );

  it("lets the override win over runtime config and null restore it", () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_INSIGHTS_HUB: "on" };
    setInsightsHubOverride(false);
    expect(isInsightsHubEnabled()).toBe(false);
    setInsightsHubOverride(null);
    expect(isInsightsHubEnabled()).toBe(true);
  });

  it("follows the PostHog flag once PostHog is running", () => {
    ph.__loaded = true;
    ph.isFeatureEnabled.mockReturnValue(true);
    expect(isInsightsHubEnabled()).toBe(true);
    expect(ph.isFeatureEnabled).toHaveBeenCalledWith(INSIGHTS_HUB_FLAG);
    ph.isFeatureEnabled.mockReturnValue(false);
    expect(isInsightsHubEnabled()).toBe(false);
  });

  it("lets the override win both ways, and null restore the real setting", () => {
    vi.stubEnv("VITE_INSIGHTS_HUB", "on");
    setInsightsHubOverride(false);
    expect(isInsightsHubEnabled()).toBe(false);
    setInsightsHubOverride(null);
    expect(isInsightsHubEnabled()).toBe(true);
    vi.stubEnv("VITE_INSIGHTS_HUB", "off");
    setInsightsHubOverride(true);
    expect(isInsightsHubEnabled()).toBe(true);
  });

  it("treats a PostHog error as off", () => {
    ph.__loaded = true;
    ph.isFeatureEnabled.mockImplementation(() => {
      throw new Error("flags unavailable");
    });
    expect(isInsightsHubEnabled()).toBe(false);
  });
});

describe("organization flags latch", () => {
  it("stays set through the replayed answer and clears on the next one", () => {
    ph.flagsLoaded = true;
    signIn();
    expect(ph.replays).toBe(1);
    expect(organizationFlagsPending()).toBe(true);
    deliverFlags();
    expect(organizationFlagsPending()).toBe(false);
    expect(ph.handlers.size).toBe(0);
  });

  it("is not set when PostHog cannot report a later answer", () => {
    ph.onFeatureFlags.mockImplementation(() => undefined);
    signIn();
    expect(organizationFlagsPending()).toBe(false);
  });
});

describe("InsightsHubGate", () => {
  it("sends hub links to Observe when the flag is off", () => {
    renderGate();
    expect(screen.getByText("observe list")).toBeInTheDocument();
    expect(screen.queryByText("hub content")).toBeNull();
  });

  it("renders the hub when the flag is on", () => {
    setInsightsHubOverride(true);
    renderGate();
    expect(screen.getByText("hub content")).toBeInTheDocument();
  });

  it("renders the hub immediately when runtime config turns the flag on", () => {
    ph.__loaded = true;
    window.__FUTURE_AGI_CONFIG__ = { VITE_INSIGHTS_HUB: "on" };
    renderGate();
    expect(screen.getByText("hub content")).toBeInTheDocument();
    expect(screen.queryByText("loading hub")).toBeNull();
  });

  it("waits for the organization's PostHog flags before deciding", () => {
    ph.__loaded = true;
    renderGate();
    expect(screen.getByText("loading hub")).toBeInTheDocument();
    expect(screen.queryByText("observe list")).toBeNull();

    // Flags for the anonymous visitor arrive before sign-in sets the group.
    act(() => deliverFlags());
    expect(screen.getByText("loading hub")).toBeInTheDocument();

    act(() => signIn());
    ph.isFeatureEnabled.mockReturnValue(true);
    act(() => deliverFlags());
    expect(screen.getByText("hub content")).toBeInTheDocument();
  });

  it("opens Observe when the organization's flags arrive with the flag off", () => {
    ph.__loaded = true;
    renderGate();
    ph.getGroups.mockReturnValue({ organization: "org-1" });
    ph.isFeatureEnabled.mockReturnValue(false);
    act(() => deliverFlags());
    expect(screen.getByText("observe list")).toBeInTheDocument();
  });

  describe("after a fresh sign-in, PostHog replays the signed-out answer", () => {
    // The login page already received the signed-out visitor's flags.
    beforeEach(() => {
      ph.__loaded = true;
      ph.flagsLoaded = true;
      ph.isFeatureEnabled.mockReturnValue(false);
      signIn();
      ph.replays = 0;
    });

    it("ignores the replay and opens the hub when the organization's answer is on", () => {
      renderGate();
      expect(ph.replays).toBe(1);
      expect(screen.getByText("loading hub")).toBeInTheDocument();
      expect(screen.queryByText("observe list")).toBeNull();

      ph.isFeatureEnabled.mockReturnValue(true);
      act(() => deliverFlags());
      expect(screen.getByText("hub content")).toBeInTheDocument();
    });

    it("opens Observe when the organization's answer is off", () => {
      renderGate();
      expect(ph.replays).toBe(1);
      expect(screen.getByText("loading hub")).toBeInTheDocument();

      act(() => deliverFlags());
      expect(screen.getByText("observe list")).toBeInTheDocument();
    });

    it("opens Observe after the time limit when no later answer arrives", () => {
      vi.useFakeTimers();
      renderGate();
      expect(screen.getByText("loading hub")).toBeInTheDocument();
      act(() => {
        vi.advanceTimersByTime(INSIGHTS_HUB_FLAG_WAIT_MS);
      });
      expect(screen.getByText("observe list")).toBeInTheDocument();
    });
  });

  it.each([
    [false, "observe list"],
    [true, "hub content"],
  ])(
    "decides at once from a returning user's persisted flags (flag %s)",
    (flag, shown) => {
      ph.__loaded = true;
      ph.flagsLoaded = true;
      // The persisted group is already this organization: nothing is owed.
      ph.getGroups.mockReturnValue({ organization: "org-1" });
      ph.isFeatureEnabled.mockReturnValue(flag);
      renderGate();
      expect(ph.replays).toBe(1);
      expect(screen.getByText(shown)).toBeInTheDocument();
    },
  );

  it("stops waiting after the time limit when no flags arrive", () => {
    vi.useFakeTimers();
    ph.__loaded = true;
    renderGate();
    expect(screen.getByText("loading hub")).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(INSIGHTS_HUB_FLAG_WAIT_MS);
    });
    expect(screen.getByText("observe list")).toBeInTheDocument();
  });
});
