import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  sources: { sources: {}, isLoading: false },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn() },
}));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template, params = {}) =>
    template.replace(/\{(\w+)\}/g, (_, key) => params[key]),
}));
vi.mock("../topicsKeys", () => ({
  topicsKeys: {
    all: ["topics"],
    config: (pid) => ["topics", "config", pid],
    org: (params) => ["topics", "org", params],
  },
  invalidateTopics: vi.fn(),
}));
vi.mock("../../useTopicsRefetchInterval", () => ({
  useTopicsRefetchInterval: () => false,
}));
vi.mock("../../topicsApi", () => ({
  useTopicSources: () => state.sources,
}));

import axios from "src/utils/axios";
import { invalidateTopics } from "../topicsKeys";
import {
  SETUP_POLL_MS,
  isConfigSorting,
  setupPollInterval,
  topicsModeFrom,
  unitWords,
  useCreateLens,
  useDisableTopics,
  useEnableTopics,
  useLensGroupsPreview,
  useLensPreview,
  useSaveTopicsConfig,
  useSetupPreview,
  useStartSetupPreview,
  useTopicsConfig,
  useTopicsMode,
} from "../configApi";

function wrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  const Wrapper = ({ children }) =>
    React.createElement(QueryClientProvider, { client }, children);
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
}

beforeEach(() => {
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.put).mockReset();
  vi.mocked(axios.post).mockReset();
  vi.mocked(invalidateTopics).mockReset();
  state.sources = { sources: {}, isLoading: false };
});

describe("topicsModeFrom", () => {
  const config = (status) => ({ status });

  it("reads null while loading", () => {
    expect(topicsModeFrom({ loading: true })).toBeNull();
  });

  it.each([
    ["previewing", "previewing"],
    ["backfilling", "backfilling"],
    ["live", "live"],
    ["paused_credits", "paused"],
  ])("maps %s to %s", (status, mode) => {
    expect(topicsModeFrom({ config: config(status) })).toBe(mode);
  });

  it("shows the bridge for an off project with a report", () => {
    expect(topicsModeFrom({ config: config("off"), hasReport: true })).toBe(
      "bridge",
    );
  });

  it("shows setup for an off project with no report", () => {
    expect(topicsModeFrom({ config: config("off"), hasReport: false })).toBe(
      "setup",
    );
  });

  it("waits for the reports before choosing", () => {
    expect(
      topicsModeFrom({ config: config("off"), hasReport: null }),
    ).toBeNull();
  });

  it.each([402, 403, 404])("shows the bridge, never setup, on a %s", (code) => {
    expect(
      topicsModeFrom({ configError: { statusCode: code }, hasReport: false }),
    ).toBe("bridge");
  });
});

// On the live stack a split's rows went 10% to 55% while the toolbar kept
// "Sorting 0%": the settings, where the toolbar reads it, were not read
// again during a re-sort after an edit.
describe("isConfigSorting", () => {
  it("polls the settings while a re-sort after an edit runs", () => {
    expect(
      isConfigSorting({
        status: "live",
        lenses: [{ id: "want", sorting: null }],
        coverage: { sorting: { done: 49, total: 512, pct: 0.1 } },
      }),
    ).toBe(true);
    expect(
      isConfigSorting({
        status: "live",
        lenses: [{ id: "want", sorting: null }],
        coverage: { sorting: null },
      }),
    ).toBe(false);
    expect(isConfigSorting({ status: "backfilling" })).toBe(true);
  });

  // Turned off or paused, a re-sort never finishes: its open progress must
  // not keep the settings polling every few seconds.
  it("stops polling a re-sort once Topics is off or paused", () => {
    const sorting = { done: 49, total: 512, pct: 0.1 };
    for (const status of ["off", "paused_credits", "previewing"]) {
      expect(
        isConfigSorting({
          status,
          lenses: [{ id: "want", sorting: null }],
          coverage: { sorting },
        }),
      ).toBe(false);
    }
  });
});

describe("unitWords", () => {
  it("reads the project's words", () => {
    expect(unitWords({ unit_label: { one: "call", many: "calls" } })).toEqual({
      one: "call",
      many: "calls",
    });
  });

  it("falls back to sessions", () => {
    expect(unitWords(undefined)).toEqual({ one: "session", many: "sessions" });
  });
});

describe("setupPollInterval", () => {
  it("polls while running", () => {
    expect(setupPollInterval({ status: "running", daily: [] })).toBe(
      SETUP_POLL_MS,
    );
  });

  it("stops on failed", () => {
    expect(setupPollInterval({ status: "failed" })).toBe(false);
  });

  it("stops once done with its days filled", () => {
    expect(
      setupPollInterval({
        status: "done",
        kind: "setup",
        daily: [{ date: "d", sessions: 1 }],
      }),
    ).toBe(false);
  });

  it("reads a done setup preview once more for its days", () => {
    expect(setupPollInterval({ status: "done", daily: [] }, 1)).toBe(
      SETUP_POLL_MS,
    );
    expect(setupPollInterval({ status: "done", daily: [] }, 2)).toBe(false);
  });

  it("never waits for days on a grouping preview", () => {
    expect(setupPollInterval({ status: "done", kind: "lens", daily: [] })).toBe(
      false,
    );
  });
});

describe("hooks", () => {
  it("reads the settings of the project", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { status: "live" } },
    });
    const { result } = renderHook(() => useTopicsConfig("p1"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith("/tracer/topics/config/", {
      params: { project_id: "p1" },
      signal: expect.anything(),
    });
    expect(result.current.data).toEqual({ status: "live" });
  });

  it("forwards request options such as upgradeRefusalHandled", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { status: "live" } },
    });
    const { result } = renderHook(
      () => useTopicsConfig("p1", { upgradeRefusalHandled: true }),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith("/tracer/topics/config/", {
      params: { project_id: "p1" },
      signal: expect.anything(),
      upgradeRefusalHandled: true,
    });
  });

  it("does not retry a settings read refused with 403", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 403 });
    const { result } = renderHook(() => useTopicsConfig("p1"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("says setup for an off project with no report", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { status: "off" } },
    });
    const { result } = renderHook(() => useTopicsMode("p1"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current).toBe("setup"));
  });

  it("says bridge for an off project with a finished report", async () => {
    state.sources = {
      sources: { want: { run: { id: "r1" } } },
      isLoading: false,
    };
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { status: "off" } },
    });
    const { result } = renderHook(() => useTopicsMode("p1"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current).toBe("bridge"));
  });

  it.each([
    [useSaveTopicsConfig, "put", "/tracer/topics/config/", { unit: "traces" }],
    [useStartSetupPreview, "post", "/tracer/topics/setup/preview/", {}],
    [
      useEnableTopics,
      "post",
      "/tracer/topics/setup/enable/",
      { preview_id: "pv", confirm: true },
    ],
    [useDisableTopics, "post", "/tracer/topics/setup/disable/", {}],
    [
      useCreateLens,
      "post",
      "/tracer/topics/lenses/",
      { name: "Plan", question: "Which plan?", mode: "auto", labels: [] },
    ],
    [
      useLensPreview,
      "post",
      "/tracer/topics/lenses/preview/",
      { question: "Which plan?", mode: "list", labels: ["A"], sample_size: 10 },
    ],
    [
      useLensGroupsPreview,
      "post",
      "/tracer/topics/lenses/preview-groups/",
      { name: "Plan", question: "Which plan?", sample_size: 500 },
    ],
  ])("%o sends %s %s", async (hook, method, path, extra) => {
    vi.mocked(axios[method]).mockResolvedValue({ data: { result: { ok: 1 } } });
    const { result } = renderHook(() => hook(), { wrapper: wrapper() });
    const body = { project_id: "p1", ...extra };
    let answer;
    await act(async () => {
      answer = await result.current.mutateAsync(body);
    });
    expect(axios[method]).toHaveBeenCalledWith(path, body);
    expect(answer).toEqual({ ok: 1 });
  });

  // Turning Topics off must not make the still-mounted live page re-read
  // (each read answers 409 once Topics is off): the settings say off at
  // once, and only they are read back.
  it("says Topics is off at once after turning it off, re-reading nothing else", async () => {
    vi.mocked(axios.post).mockResolvedValue({ data: { result: {} } });
    const client = new QueryClient();
    client.setQueryData(["topics", "config", "p1"], {
      project_id: "p1",
      status: "live",
      enabled: true,
    });
    client.setQueryData(["topics", "org", { range: "7d" }], { rows: [] });
    const Wrapper = ({ children }) =>
      React.createElement(QueryClientProvider, { client }, children);
    Wrapper.propTypes = { children: PropTypes.node };
    const { result } = renderHook(() => useDisableTopics(), {
      wrapper: Wrapper,
    });
    await act(async () => {
      await result.current.mutateAsync({ project_id: "p1" });
    });
    expect(client.getQueryData(["topics", "config", "p1"])).toMatchObject({
      status: "off",
      enabled: false,
    });
    expect(invalidateTopics).not.toHaveBeenCalled();
    // All projects counted this project: its reads load fresh.
    expect(
      client.getQueryState(["topics", "org", { range: "7d" }]).isInvalidated,
    ).toBe(true);
  });

  it("refreshes Topics after turning it on", async () => {
    vi.mocked(axios.post).mockResolvedValue({ data: { result: {} } });
    const { result } = renderHook(() => useEnableTopics(), {
      wrapper: wrapper(),
    });
    await act(async () => {
      await result.current.mutateAsync({ project_id: "p1", confirm: true });
    });
    expect(invalidateTopics).toHaveBeenCalledWith(expect.anything(), "p1");
  });

  it("reads a preview by its id", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          status: "done",
          kind: "setup",
          daily: [{ date: "d", sessions: 3 }],
        },
      },
    });
    const { result } = renderHook(() => useSetupPreview("pv1"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/tracer/topics/setup/preview/pv1/",
      { signal: expect.anything() },
    );
  });

  it("reads no preview without an id", () => {
    renderHook(() => useSetupPreview(null), { wrapper: wrapper() });
    expect(axios.get).not.toHaveBeenCalled();
  });
});
