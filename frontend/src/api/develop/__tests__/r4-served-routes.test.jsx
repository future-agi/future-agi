import React from "react";
import PropTypes from "prop-types";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import useLaneCalls from "src/sections/common/Lenses/useLaneCalls";
import {
  callReadServed,
  useCall,
  useConnectMachines,
  useRunSourceCatalog,
  useVoiceSummary,
} from "../r4";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { get, post: vi.fn() } };
});

let client;
function Wrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
Wrapper.propTypes = { children: PropTypes.node.isRequired };
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  get.mockReset();
});
afterEach(() => {
  cleanup();
  client.clear();
});

it("has entries for the served routes only", () => {
  const r4 = endpoints.develop.r4;
  expect(r4.connectMachines).toBe("/model-hub/r4/connect/machines/");
  expect(r4.runActivity("r-1")).toBe("/model-hub/r4/runs/r-1/activity/");
  expect(r4.runControl("r-1")).toBe("/model-hub/r4/runs/r-1/control/");
  expect(r4.runPaths("r-1")).toBe("/model-hub/r4/runs/r-1/paths/");
  expect(r4.catalog).toBeUndefined();
});

it("asks for no call by its id: no route serves one", () => {
  expect(endpoints.develop.r4.call).toBeUndefined();
  expect(callReadServed()).toBe(false);
  const { result } = renderHook(() => useCall("call-1"), { wrapper: Wrapper });
  // Not loading, and no failed read: the value on screen says where the call is.
  expect(result.current.isLoading).toBe(false);
  expect(result.current.isError).toBe(false);
  expect(get).not.toHaveBeenCalled();
});

it("shows a cut call as an error, never as still loading", () => {
  const { result } = renderHook(
    () => useLaneCalls([{ value: '{"call_id": "call-1", "turns": [{"ro' }]),
    { wrapper: Wrapper },
  );
  expect(result.current).toMatchObject({
    calls: [null],
    loading: false,
    error: true,
  });
  expect(get).not.toHaveBeenCalled();
});

it("reads the voice summary from the served route", async () => {
  // The answer for a dataset without calls (DatasetVoiceSummaryResponse).
  const summary = {
    dataset_id: "ds-1",
    voice: false,
    thresholds: {
      latency_p90_ms: 2000,
      kept_talking_ms: 1000,
      wer: 0.1,
      talk_ratio: [0.35, 0.65],
    },
    personas: [],
    runs: [
      {
        run_id: "r-1",
        label: "#14",
        name: "Describe v2-gpt-4o",
        tries: { total: 4, by_sha: [] },
        voice: false,
      },
    ],
    sources: { recording: 0, provider: 0 },
  };
  get.mockResolvedValue({ data: { status: true, result: summary } });
  const { result } = renderHook(
    () => useVoiceSummary("ds-1", { runIds: ["r-1"] }),
    { wrapper: Wrapper },
  );
  await waitFor(() => expect(result.current.data).toEqual(summary));
  expect(get).toHaveBeenCalledWith(
    "/model-hub/r4/datasets/ds-1/voice-summary/",
    { params: { runs: "r-1", baseline: undefined } },
  );
});

it("reads the machines from the served route", async () => {
  get.mockResolvedValue({
    data: {
      result: {
        results: [{ id: "m-1" }],
        offset: 0,
        limit: 50,
        has_more: false,
      },
    },
  });
  const { result } = renderHook(() => useConnectMachines(), {
    wrapper: Wrapper,
  });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(get).toHaveBeenCalledWith("/model-hub/r4/connect/machines/");
  expect(result.current.data.results).toEqual([{ id: "m-1" }]);
});

it("sends no request for the run-source catalog while it has no entry", async () => {
  const { result } = renderHook(() => useRunSourceCatalog(), {
    wrapper: Wrapper,
  });
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(result.current.fetchStatus).toBe("idle");
  expect(get).not.toHaveBeenCalled();
});
