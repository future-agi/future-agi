import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  hub: true,
  live: true,
  insights: { allowed: true, isLoading: false },
  fetchConfig: vi.fn(),
}));

vi.mock("src/sections/insights-hub/insightsHubFlag", () => ({
  useInsightsHubEnabled: () => state.hub,
}));
vi.mock("../../../topicsLiveFlag", () => ({
  useTopicsLiveEnabled: () => state.live,
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSIGHTS: "insights" },
  useFeatureAllowed: (_feature, opts) => {
    if (opts?.enabled === false) {
      return { allowed: false, isLoading: false };
    }
    return state.insights;
  },
}));
vi.mock("../../api/configApi", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchTopicsConfig: (...args) => state.fetchConfig(...args),
}));

import { useObserveTopicColumn } from "../useObserveTopicColumn";

function makeWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  };
}

beforeEach(() => {
  state.hub = true;
  state.live = true;
  state.insights = { allowed: true, isLoading: false };
  state.fetchConfig.mockReset();
  state.fetchConfig.mockResolvedValue({
    project_id: "p1",
    enabled: true,
    status: "live",
    unit: "sessions",
    lenses: [{ id: "want", name: "What users want" }],
  });
});

describe("useObserveTopicColumn config gating", () => {
  it("does not request /tracer/topics/config/ when live Topics is off", () => {
    state.live = false;
    const { result } = renderHook(
      () => useObserveTopicColumn({ projectId: "p1", list: "traces" }),
      { wrapper: makeWrapper() },
    );
    expect(state.fetchConfig).not.toHaveBeenCalled();
    expect(result.current.enabled).toBe(false);
  });

  it("does not request /tracer/topics/config/ when Insights capability is locked", () => {
    state.insights = { allowed: false, isLoading: false };
    const { result } = renderHook(
      () => useObserveTopicColumn({ projectId: "p1", list: "traces" }),
      { wrapper: makeWrapper() },
    );
    expect(state.fetchConfig).not.toHaveBeenCalled();
    expect(result.current.enabled).toBe(false);
  });

  it("does not request /tracer/topics/config/ while capabilities are loading", () => {
    state.insights = { allowed: true, isLoading: true };
    const { result } = renderHook(
      () => useObserveTopicColumn({ projectId: "p1", list: "traces" }),
      { wrapper: makeWrapper() },
    );
    expect(state.fetchConfig).not.toHaveBeenCalled();
    expect(result.current.enabled).toBe(false);
  });

  it("requests /tracer/topics/config/ and enables the column when hub, live Topics, and Insights capability are active", async () => {
    const { result } = renderHook(
      () => useObserveTopicColumn({ projectId: "p1", list: "traces" }),
      { wrapper: makeWrapper() },
    );
    await waitFor(() => expect(result.current.enabled).toBe(true));
    expect(state.fetchConfig).toHaveBeenCalledTimes(1);
    expect(state.fetchConfig).toHaveBeenCalledWith(
      "p1",
      expect.any(AbortSignal),
    );
    expect(result.current.lenses).toEqual([
      { id: "want", name: "What users want" },
    ]);
  });
});
