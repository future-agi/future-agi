import React from "react";
import { act, render, screen } from "@testing-library/react";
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
  INSIGHTS_HUB_FLAG,
  INSIGHTS_HUB_FLAG_WAIT_MS,
  isInsightsHubEnabled,
  setInsightsHubOverride,
} from "../insightsHubFlag";
import InsightsHubGate from "../InsightsHubGate";

// The callback PostHog calls when this organization's flags arrive.
let deliverFlags = () => {};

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
  ph.__loaded = false;
  ph.isFeatureEnabled.mockReset().mockReturnValue(undefined);
  ph.getGroups.mockReset().mockReturnValue({});
  ph.onFeatureFlags.mockReset().mockImplementation((callback) => {
    deliverFlags = callback;
    return () => {};
  });
});

afterEach(() => {
  setInsightsHubOverride(null);
  vi.unstubAllEnvs();
  vi.useRealTimers();
});

describe("insightsHub flag", () => {
  it("is off without the build setting or PostHog", () => {
    expect(isInsightsHubEnabled()).toBe(false);
  });

  it.each(["on", "true", "1", " ON "])("is on when the build sets %j", (value) => {
    vi.stubEnv("VITE_INSIGHTS_HUB", value);
    expect(isInsightsHubEnabled()).toBe(true);
  });

  it.each(["off", "", "no"])("stays off when the build sets %j", (value) => {
    vi.stubEnv("VITE_INSIGHTS_HUB", value);
    expect(isInsightsHubEnabled()).toBe(false);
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

  it("waits for the organization's PostHog flags before deciding", () => {
    ph.__loaded = true;
    renderGate();
    expect(screen.getByText("loading hub")).toBeInTheDocument();
    expect(screen.queryByText("observe list")).toBeNull();

    // Flags for the anonymous visitor arrive before sign-in sets the group.
    act(() => deliverFlags());
    expect(screen.getByText("loading hub")).toBeInTheDocument();

    ph.getGroups.mockReturnValue({ organization: "org-1" });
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
