import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const ph = vi.hoisted(() => ({
  __loaded: false,
  isFeatureEnabled: vi.fn(),
  onFeatureFlags: vi.fn(),
  getGroups: vi.fn(),
}));
vi.mock("posthog-js", () => ({ default: ph }));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div>loading hub</div>,
}));

import {
  isInsightsHubEnabled,
  setInsightsHubOverride,
} from "../insightsHubFlag";
import InsightsHubGate from "../InsightsHubGate";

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
  vi.stubEnv("VITE_INSIGHTS_HUB", "");
  ph.__loaded = false;
  ph.isFeatureEnabled.mockReset().mockReturnValue(false);
  ph.getGroups.mockReset().mockReturnValue({});
  ph.onFeatureFlags.mockReset();
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  setInsightsHubOverride(null);
  vi.unstubAllEnvs();
});

describe("insightsHub flag", () => {
  it("is on by default without any build setting or PostHog", () => {
    expect(isInsightsHubEnabled()).toBe(true);
  });

  it.each(["on", "true", "1", " ON "])(
    "is on when the build sets %j",
    (value) => {
      vi.stubEnv("VITE_INSIGHTS_HUB", value);
      expect(isInsightsHubEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "turns off when the build sets %j",
    (value) => {
      vi.stubEnv("VITE_INSIGHTS_HUB", value);
      expect(isInsightsHubEnabled()).toBe(false);
    },
  );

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
      vi.stubEnv("VITE_INSIGHTS_HUB", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_INSIGHTS_HUB: value };
      expect(isInsightsHubEnabled()).toBe(false);
    },
  );

  it("lets the override win over runtime config and null restore it", () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_INSIGHTS_HUB: "on" };
    setInsightsHubOverride(false);
    expect(isInsightsHubEnabled()).toBe(false);
    setInsightsHubOverride(null);
    expect(isInsightsHubEnabled()).toBe(true);
  });

  it("stays on regardless of PostHog state or errors", () => {
    ph.__loaded = true;
    ph.isFeatureEnabled.mockReturnValue(false);
    expect(isInsightsHubEnabled()).toBe(true);
    expect(ph.isFeatureEnabled).not.toHaveBeenCalled();

    ph.isFeatureEnabled.mockImplementation(() => {
      throw new Error("flags unavailable");
    });
    expect(isInsightsHubEnabled()).toBe(true);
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
});

describe("InsightsHubGate", () => {
  it("renders the hub immediately by default without waiting on PostHog", () => {
    ph.__loaded = true;
    ph.isFeatureEnabled.mockReturnValue(false);
    renderGate();
    expect(screen.getByText("hub content")).toBeInTheDocument();
    expect(screen.queryByText("loading hub")).toBeNull();
    expect(ph.onFeatureFlags).not.toHaveBeenCalled();
  });

  it("sends hub links to Observe when turned off via override or runtime config", () => {
    setInsightsHubOverride(false);
    renderGate();
    expect(screen.getByText("observe list")).toBeInTheDocument();
    expect(screen.queryByText("hub content")).toBeNull();
  });

  it("sends hub links to Observe when runtime config sets off", () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_INSIGHTS_HUB: "off" };
    renderGate();
    expect(screen.getByText("observe list")).toBeInTheDocument();
    expect(screen.queryByText("hub content")).toBeNull();
  });
});
