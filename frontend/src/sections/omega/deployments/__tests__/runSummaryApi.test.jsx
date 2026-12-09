import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";
import { API_CONTRACT_EXCEPTIONS } from "src/api/contracts/api-contract-exceptions";
import { apiPath } from "src/api/contracts/api-surface";
import {
  TracerProjectRunSummaryBatchQueryParams,
  TracerProjectRunSummaryBatchResponse,
  TracerProjectRunSummaryReadQueryParams,
  TracerProjectRunSummaryReadResponse,
} from "src/generated/api-contracts/api.zod";

import {
  RUN_METRICS_ERROR,
  RUN_SUMMARY_BATCH_MAX,
  RUN_WINDOWS,
  runSummariesRequests,
  runSummaryError,
  runSummaryRequest,
  useRunSummaries,
  useRunSummary,
} from "../api/runSummaryApi";
import {
  PROJECT_A,
  PROJECT_B,
  emptyRunSummary,
  invalidWindowError,
  networkError,
  outOfScopeError,
  runSummaries,
  runSummary,
  serverError,
} from "./fixtures/runSummary";

// The real endpoints map (so the URLs are the registered ones); only the
// transport is replaced.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});

function wrapper() {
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

// FA's tracer views answer {status, result}; the hooks read `result`.
const ok = (body) => ({ data: { status: true, result: body } });

beforeEach(() => {
  axios.get.mockReset();
});

describe("run summary contract", () => {
  it("has no contract exception for either run summary route", () => {
    expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(
      "/tracer/project/{project_id}/run-summary/",
    );
    expect(API_CONTRACT_EXCEPTIONS).not.toHaveProperty(
      "/tracer/project/run-summary/",
    );
  });

  it("builds both client URLs from the generated contract", () => {
    expect(endpoints.project.runSummary("p1")).toBe(
      apiPath("/tracer/project/{project_id}/run-summary/", {
        project_id: "p1",
      }),
    );
    expect(endpoints.project.runSummary("p1")).toBe(
      "/tracer/project/p1/run-summary/",
    );
    expect(endpoints.project.runSummaries()).toBe(
      apiPath("/tracer/project/run-summary/"),
    );
  });

  it("sends only the query parameters the generated contract declares", () => {
    const one = runSummaryRequest(PROJECT_A, "7d");
    expect(
      TracerProjectRunSummaryReadQueryParams.strict().parse(one.params),
    ).toEqual({ window: "7d" });
    const [batch] = runSummariesRequests([PROJECT_B, PROJECT_A], "30d");
    expect(
      TracerProjectRunSummaryBatchQueryParams.strict().parse(batch.params),
    ).toEqual({ project_ids: `${PROJECT_A},${PROJECT_B}`, window: "30d" });
  });

  it("reads the summary shape the generated contract describes", () => {
    expect(() =>
      TracerProjectRunSummaryReadResponse.parse({
        status: true,
        result: runSummary(),
      }),
    ).not.toThrow();
    expect(() =>
      TracerProjectRunSummaryBatchResponse.parse({
        status: true,
        result: runSummaries([runSummary()]),
      }),
    ).not.toThrow();
  });

  it("reads an empty-window summary with null figures, single and batch", () => {
    const single = {
      status: true,
      result: emptyRunSummary(PROJECT_A, "7d"),
    };
    const batch = {
      status: true,
      result: runSummaries([emptyRunSummary(PROJECT_A, "7d")], "7d"),
    };
    expect(TracerProjectRunSummaryReadResponse.parse(single)).toEqual(single);
    expect(TracerProjectRunSummaryBatchResponse.parse(batch)).toEqual(batch);
  });

  it("reads a latency whose percentiles are null, single and batch", () => {
    const summary = runSummary(PROJECT_A, "24h", {
      latency_ms: { p50: null, p95: null },
    });
    const single = { status: true, result: summary };
    const batch = { status: true, result: runSummaries([summary], "24h") };
    expect(TracerProjectRunSummaryReadResponse.parse(single)).toEqual(single);
    expect(TracerProjectRunSummaryBatchResponse.parse(batch)).toEqual(batch);
  });
});

describe("run summary requests", () => {
  it("offers the three windows the API accepts", () => {
    expect(RUN_WINDOWS).toEqual(["24h", "7d", "30d"]);
    expect(RUN_SUMMARY_BATCH_MAX).toBe(50);
  });

  it("asks one project's summary at its own path with the window", () => {
    expect(runSummaryRequest(PROJECT_A, "7d")).toEqual({
      url: `/tracer/project/${PROJECT_A}/run-summary/`,
      params: { window: "7d" },
    });
  });

  it("encodes the project id into the path", () => {
    expect(runSummaryRequest("a/b c", "24h").url).toBe(
      "/tracer/project/a%2Fb%20c/run-summary/",
    );
  });

  it("refuses a window the API does not accept before asking", () => {
    expect(() => runSummaryRequest(PROJECT_A, "1h")).toThrow(
      expect.objectContaining({ kind: "invalid_window" }),
    );
  });

  it("asks the batch once with comma-joined, de-duplicated ids", () => {
    expect(
      runSummariesRequests([PROJECT_B, PROJECT_A, null, "", PROJECT_B], "24h"),
    ).toEqual([
      {
        url: "/tracer/project/run-summary/",
        params: { project_ids: `${PROJECT_A},${PROJECT_B}`, window: "24h" },
      },
    ]);
  });

  it("asks nothing when no project is linked", () => {
    expect(runSummariesRequests([null, undefined, ""], "24h")).toEqual([]);
  });

  it("splits more than 50 ids into batches of at most 50", () => {
    const ids = Array.from(
      { length: 120 },
      (_, i) => `p-${String(i).padStart(3, "0")}`,
    );
    const requests = runSummariesRequests(ids, "24h");
    expect(requests).toHaveLength(3);
    expect(requests.map((r) => r.params.project_ids.split(",").length)).toEqual(
      [50, 50, 20],
    );
  });
});

describe("run summary error mapping", () => {
  it("names a refused window", () => {
    expect(runSummaryError(invalidWindowError())).toMatchObject({
      kind: "invalid_window",
      statusCode: 400,
    });
  });

  it("names a project outside this workspace", () => {
    expect(runSummaryError(outOfScopeError())).toMatchObject({
      kind: "out_of_scope",
      statusCode: 404,
    });
  });

  it.each([
    ["a server failure", serverError()],
    ["a network failure", networkError()],
    ["nothing at all", undefined],
  ])("reads %s as metrics that could not load", (_, raw) => {
    const mapped = runSummaryError(raw);
    expect(mapped.kind).toBe("unavailable");
    expect(mapped.message).toBe(RUN_METRICS_ERROR);
    expect(RUN_METRICS_ERROR).toBe("Couldn't load run metrics");
  });

  it("keeps an already mapped error as it is", () => {
    const mapped = runSummaryError(outOfScopeError());
    expect(runSummaryError(mapped)).toBe(mapped);
  });
});

describe("useRunSummary", () => {
  it("reads one project's summary for the window", async () => {
    axios.get.mockResolvedValue(ok(runSummary(PROJECT_A, "30d")));
    const { result } = renderHook(() => useRunSummary(PROJECT_A, "30d"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      `/tracer/project/${PROJECT_A}/run-summary/`,
      { params: { window: "30d" } },
    );
    expect(result.current.data).toEqual(runSummary(PROJECT_A, "30d"));
  });

  it("asks nothing without a project", () => {
    renderHook(() => useRunSummary(null, "24h"), { wrapper: wrapper() });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("hands back a mapped error when the project is out of scope", async () => {
    axios.get.mockRejectedValue(outOfScopeError());
    const { result } = renderHook(() => useRunSummary(PROJECT_A, "24h"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({ kind: "out_of_scope" });
  });

  it("returns an empty-window summary unchanged", async () => {
    const empty = emptyRunSummary(PROJECT_A);
    axios.get.mockResolvedValue(ok(empty));
    const { result } = renderHook(() => useRunSummary(PROJECT_A, "24h"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(empty);
  });

  it("keeps a window with no runs as nulls, never zeros", async () => {
    axios.get.mockResolvedValue(ok(emptyRunSummary(PROJECT_A)));
    const { result } = renderHook(() => useRunSummary(PROJECT_A, "24h"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toMatchObject({
      runs: 0,
      error_rate: null,
      latency_ms: null,
      cost: null,
      last_run_at: null,
    });
  });
});

describe("useRunSummaries", () => {
  it("reads every linked project in one call and indexes them by id", async () => {
    axios.get.mockResolvedValue(
      ok(runSummaries([runSummary(PROJECT_A), emptyRunSummary(PROJECT_B)])),
    );
    const { result } = renderHook(
      () => useRunSummaries([PROJECT_B, PROJECT_A, null], "24h"),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(axios.get).toHaveBeenCalledWith("/tracer/project/run-summary/", {
      params: { project_ids: `${PROJECT_A},${PROJECT_B}`, window: "24h" },
    });
    expect(result.current.data.byProject[PROJECT_A].runs).toBe(128);
    expect(result.current.data.byProject[PROJECT_B].runs).toBe(0);
  });

  it("leaves an omitted id out of the index", async () => {
    axios.get.mockResolvedValue(ok(runSummaries([runSummary(PROJECT_A)])));
    const { result } = renderHook(
      () => useRunSummaries([PROJECT_A, PROJECT_B], "24h"),
      { wrapper: wrapper() },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.byProject[PROJECT_B]).toBeUndefined();
  });

  it("asks nothing when no project is linked", () => {
    renderHook(() => useRunSummaries([null], "24h"), { wrapper: wrapper() });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("hands back a mapped error when the batch fails", async () => {
    axios.get.mockRejectedValue(serverError());
    const { result } = renderHook(() => useRunSummaries([PROJECT_A], "24h"), {
      wrapper: wrapper(),
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({
      kind: "unavailable",
      message: RUN_METRICS_ERROR,
    });
  });
});
