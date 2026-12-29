import React from "react";
import PropTypes from "prop-types";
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
import { useTopicsReadable } from "../useTopicsReadable";

function makeWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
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
    // Nobody asked for Topics in Observe: a refusal is not told of.
    expect(state.fetchConfig).toHaveBeenCalledWith(
      "p1",
      expect.any(AbortSignal),
      { upgradeRefusalHandled: true },
    );
    expect(result.current.lenses).toEqual([
      { id: "want", name: "What users want" },
    ]);
  });
});

describe("whether Topics can be read elsewhere in Observe", () => {
  const read = (options) =>
    renderHook(() => useTopicsReadable("p1", options), {
      wrapper: makeWrapper(),
    }).result;

  it("is known from the project's settings, with what Topics counts", async () => {
    state.fetchConfig.mockResolvedValue({
      project_id: "p1",
      status: "live",
      unit: "traces",
    });
    const result = read();
    // Not known yet is not the same as no.
    expect(result.current).toMatchObject({ readable: false, asking: true });
    await waitFor(() => expect(result.current.readable).toBe(true));
    expect(result.current).toMatchObject({ asking: false, unit: "traces" });
  });

  it("asks nothing before it is wanted", () => {
    expect(read({ enabled: false }).current).toMatchObject({
      readable: false,
      asking: false,
    });
    expect(state.fetchConfig).not.toHaveBeenCalled();
  });

  it.each([
    ["the switch is off", () => (state.hub = false)],
    ["live Topics is off", () => (state.live = false)],
    [
      "the plan has no Insights",
      () => (state.insights = { allowed: false, isLoading: false }),
    ],
  ])("asks nothing where %s", (_, change) => {
    change();
    expect(read().current.readable).toBe(false);
    expect(state.fetchConfig).not.toHaveBeenCalled();
  });

  it("is no where the server refuses, or Topics is not live", async () => {
    state.fetchConfig.mockRejectedValueOnce({ statusCode: 402 });
    const refused = read();
    await waitFor(() => expect(refused.current.asking).toBe(false));
    expect(state.fetchConfig).toHaveBeenCalledTimes(1);
    expect(refused.current.readable).toBe(false);
    state.fetchConfig.mockResolvedValue({ project_id: "p1", status: "off" });
    const off = read();
    await waitFor(() => expect(off.current.config).toBeTruthy());
    expect(off.current.readable).toBe(false);
  });
});
