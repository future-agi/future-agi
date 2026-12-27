import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { mockGet, mockPost, mockRunRead } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockRunRead: vi.fn(),
}));

// Mock ONLY the HTTP transport layer; keep real endpoints, real r4.js,
// real experiment-run-traces.js, real generatedApi, real PathsView, real TracesView.
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: {
      ...actual.default,
      get: mockGet,
      post: mockPost,
    },
  };
});

// The run read (GET /model-hub/experiment-runs/{run_id}/) is served on dev
// now; it goes through the generated client's own transport, so stub that one
// call and keep every other generated function real.
vi.mock("src/generated/api-contracts/api", async () => {
  const actual = await vi.importActual("src/generated/api-contracts/api");
  return { ...actual, experimentRunRead: mockRunRead };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "admin" }),
}));

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

import * as generatedApi from "src/generated/api-contracts/api";
import { endpoints } from "src/utils/axios";
import { useExperimentRunHeader } from "src/api/develop/experiment-run-traces";
import ExperimentRunTracesPanel from "src/sections/develop-detail/ExperimentTab/ExperimentRunTracesPanel";
import PathsView from "src/sections/experiment-detail/paths/PathsView";
import TracesView from "src/sections/experiment-detail/traces/TracesView";

let queryClient;

function TestProviders({
  children,
  initialEntries = ["/dashboard/develop/experiment/exp-1/paths"],
}) {
  return (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={initialEntries}>{children}</MemoryRouter>
    </QueryClientProvider>
  );
}

TestProviders.propTypes = {
  children: PropTypes.node.isRequired,
  initialEntries: PropTypes.arrayOf(PropTypes.string),
};

beforeEach(() => {
  queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
  mockGet.mockReset();
  mockPost.mockReset();
  mockRunRead.mockReset();
  mockGet.mockResolvedValue({ data: { result: { results: [] } } });
  mockRunRead.mockImplementation(async (runId) => ({
    data: { status: true, result: { run_id: runId } },
  }));
});

afterEach(() => {
  cleanup();
  queryClient.clear();
});

describe("Unmocked PathsView + r4.js + axios endpoints", () => {
  it("reads the paths of both runs from the served route", async () => {
    render(
      <TestProviders
        initialEntries={["/dashboard/develop/experiment/exp-1/paths"]}
      >
        <PathsView
          datasetId="ds-1"
          experimentId="exp-1"
          runIds={["run-1", "run-2"]}
          baselineId="run-1"
        />
      </TestProviders>,
    );

    const pathsCalls = () =>
      mockGet.mock.calls
        .map(([url]) => String(url))
        .filter((url) => url.includes("/paths"));
    await waitFor(() =>
      expect(pathsCalls()).toEqual([
        "/model-hub/r4/runs/run-2/paths/",
        "/model-hub/r4/runs/run-1/paths/",
      ]),
    );
    expect(screen.queryByTestId("paths-not-in-release")).toBeNull();
  });

  it("renders PathsView cleanly without throwing when endpoints.develop.r4.runPaths is absent", async () => {
    const savedRunPaths = endpoints.develop.r4.runPaths;
    delete endpoints.develop.r4.runPaths;

    try {
      render(
        <TestProviders
          initialEntries={["/dashboard/develop/experiment/exp-1/paths"]}
        >
          <PathsView
            datasetId="ds-1"
            experimentId="exp-1"
            runIds={["run-1", "run-2"]}
            baselineId="run-1"
          />
        </TestProviders>,
      );

      expect(screen.getByTestId("paths-view")).toBeInTheDocument();
      expect(screen.getByTestId("paths-not-in-release")).toHaveTextContent(
        /Not available in this release/i,
      );
      expect(
        screen.getByRole("link", { name: /Open Matrix/i }),
      ).toBeInTheDocument();

      const pathsCalls = mockGet.mock.calls.filter(([url]) =>
        String(url).includes("/paths"),
      );
      expect(pathsCalls).toHaveLength(0);
    } finally {
      endpoints.develop.r4.runPaths = savedRunPaths;
    }
  });

  it.each([
    // What the axios layer rejects with for a 404 without an error body.
    ["the axios layer's error", { statusCode: 404 }],
    ["a plain response error", { response: { status: 404 } }],
  ])("falls back to unsupported on an older server's 404: %s", async (_, error) => {
    mockGet.mockImplementation((url) =>
      String(url).includes("/paths/")
        ? Promise.reject(error)
        : Promise.resolve({ data: { result: { results: [] } } }),
    );

    render(
      <TestProviders
        initialEntries={["/dashboard/develop/experiment/exp-1/paths"]}
      >
        <PathsView
          datasetId="ds-1"
          experimentId="exp-1"
          runIds={["run-1"]}
          baselineId="run-1"
        />
      </TestProviders>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("paths-not-in-release")).toHaveTextContent(
        /Not available in this release/i,
      ),
    );
    expect(
      screen.getByRole("link", { name: /Open Matrix/i }),
    ).toBeInTheDocument();
  });
});

describe("Unmocked TracesView + experiment-run-traces.js + axios endpoints", () => {
  it("invokes real generated /model-hub/experiment-runs/{run_id}/traces/ client and renders empty and unjoined states cleanly", async () => {
    expect(typeof generatedApi.experimentRunTracesList).toBe("function");
    expect(typeof generatedApi.experimentRunRead).toBe("function");

    mockGet.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          run_id: "run-1",
          traces: [],
          not_joined: [],
          items_with_trace: 0,
          limit: 100,
          offset: 0,
          has_more: false,
        },
      },
    });

    render(
      <TestProviders
        initialEntries={["/dashboard/develop/experiment/exp-1/traces"]}
      >
        <TracesView experimentId="exp-1" runId="run-1" />
      </TestProviders>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("run-traces-empty")).toHaveTextContent(
        /No traces were recorded for this run/i,
      ),
    );
    expect(mockGet).toHaveBeenCalledWith(
      "/model-hub/experiment-runs/run-1/traces/?limit=100&offset=0",
      expect.objectContaining({
        signal: expect.any(AbortSignal),
      }),
    );

    cleanup();
    queryClient.clear();

    mockGet.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          run_id: "run-2",
          traces: [],
          not_joined: [
            { trace_id: "trace-a", reason: "no_run_id" },
            { trace_id: "trace-b", reason: "not_found" },
          ],
          items_with_trace: 2,
          limit: 100,
          offset: 0,
          has_more: false,
        },
      },
    });

    render(
      <TestProviders
        initialEntries={["/dashboard/develop/experiment/exp-1/traces"]}
      >
        <TracesView experimentId="exp-1" runId="run-2" />
      </TestProviders>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("run-traces-empty")).toHaveTextContent(
        /2 could not be joined to span data/i,
      ),
    );
  });

  it("renders populated traces cleanly via real experiment-run-traces.js", async () => {
    // Every field of ExperimentRunTraceSerializer, and no other.
    const trace = (more) => ({
      root_span_id: "root-1",
      trial_number: 1,
      trace_run_id: "run-3",
      project_id: "proj-1",
      root_span_name: "native.prompt.trial",
      start_time: "2026-12-24T09:00:00+00:00",
      span_count: 1,
      trace_example_id: null,
      trace_trial: 1,
      ...more,
    });
    mockGet.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          run_id: "run-3",
          traces: [
            trace({
              trace_id: "trace-ok-1",
              example_id: "ex-1",
              item_status: "completed",
              latency_ms: 1250,
              tokens: 1500,
              cost_usd: 0.012,
            }),
            trace({
              trace_id: "trace-err-2",
              example_id: "ex-2",
              item_status: "failed",
              latency_ms: 340,
              tokens: null,
              cost_usd: null,
            }),
          ],
          not_joined: [],
          items_with_trace: 200,
          limit: 100,
          offset: 0,
          has_more: true,
        },
      },
    });

    render(
      <TestProviders
        initialEntries={["/dashboard/develop/experiment/exp-1/traces"]}
      >
        <TracesView experimentId="exp-1" runId="run-3" />
      </TestProviders>,
    );

    const rows = await screen.findAllByTestId("run-trace-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveAttribute("data-trace-id", "trace-ok-1");
    expect(rows[1]).toHaveAttribute("data-trace-id", "trace-err-2");
    // The line adds up this page only, and says so when there are more.
    expect(screen.getByTestId("run-traces-summary")).toHaveTextContent(
      "This page: 2 traces · 1 error · p50 340 ms · p90 1.3 s · $0.012",
    );
    const cells = (row) =>
      within(row)
        .getAllByRole("cell")
        .map((cell) => cell.textContent);
    expect(cells(rows[0])).toEqual([
      "ex-1",
      "1",
      "ok",
      "1.3 s",
      "1,500",
      "$0.012",
      "Open",
    ]);
    expect(cells(rows[1])).toEqual([
      "ex-2",
      "1",
      "error",
      "340 ms",
      "–",
      "–",
      "Open",
    ]);
    // Nothing the route does not send: no column and no filter for it.
    expect(
      screen.getAllByRole("columnheader").map((head) => head.textContent),
    ).toEqual(["Row", "Try", "Status", "Duration", "Tokens", "Cost", ""]);
    expect(screen.queryByLabelText("Failed eval")).toBeNull();
  });

  it("reads the run header through the served /model-hub/experiment-runs/{run_id}/ route", async () => {
    expect(typeof generatedApi.experimentRunRead).toBe("function");
    expect(endpoints.develop.experimentRuns.detail).toBeUndefined();

    const { result } = renderHook(() => useExperimentRunHeader("run-9"), {
      wrapper: ({ children }) => <TestProviders>{children}</TestProviders>,
    });

    await waitFor(() =>
      expect(result.current.data).toEqual({ run_id: "run-9" }),
    );
    expect(result.current.isError).toBe(false);
    expect(mockRunRead).toHaveBeenCalledTimes(1);
    expect(mockRunRead.mock.calls[0][0]).toBe("run-9");
    expect(mockGet).not.toHaveBeenCalled();
  });
});

describe("Unmocked ExperimentRunTracesPanel + experiment-run-traces.js + axios endpoints", () => {
  it("reads each run through the served run route and renders empty, unjoined, and populated states without a load error", async () => {
    expect(typeof generatedApi.experimentRunRead).toBe("function");
    expect(typeof generatedApi.experimentRunTracesList).toBe("function");
    expect(endpoints.develop.experimentRuns.detail).toBeUndefined();

    // 1. Empty state
    mockGet.mockImplementation((url) => {
      if (
        url === "/model-hub/experiment-runs/run-empty/traces/?limit=50&offset=0"
      ) {
        return Promise.resolve({
          data: {
            status: true,
            result: {
              run_id: "run-empty",
              traces: [],
              not_joined: [],
              items_with_trace: 0,
              limit: 50,
              offset: 0,
              has_more: false,
            },
          },
        });
      }
      const err = new Error(`Unexpected GET ${url}`);
      err.response = { status: 404 };
      return Promise.reject(err);
    });

    render(
      <TestProviders initialEntries={["/dashboard/develop/ds-1?run=run-empty"]}>
        <ExperimentRunTracesPanel runId="run-empty" />
      </TestProviders>,
    );

    await waitFor(() =>
      expect(
        screen.getByText("No trace of this run is in the trace store yet."),
      ).toBeInTheDocument(),
    );
    expect(screen.getByText("SDK run run-empty")).toBeInTheDocument();
    expect(screen.getByTestId("experiment-run-traces-count")).toHaveTextContent(
      "0 items with a trace",
    );
    expect(
      screen.queryByTestId("experiment-run-traces-error"),
    ).not.toBeInTheDocument();
    expect(mockGet).toHaveBeenCalledTimes(1);
    expect(mockGet).toHaveBeenCalledWith(
      "/model-hub/experiment-runs/run-empty/traces/?limit=50&offset=0",
      expect.objectContaining({
        signal: expect.any(AbortSignal),
      }),
    );

    cleanup();
    queryClient.clear();
    mockGet.mockReset();

    // 2. Unjoined state
    mockGet.mockImplementation((url) => {
      if (
        url ===
        "/model-hub/experiment-runs/run-unjoined/traces/?limit=50&offset=0"
      ) {
        return Promise.resolve({
          data: {
            status: true,
            result: {
              run_id: "run-unjoined",
              traces: [],
              not_joined: [
                {
                  trace_id: "trace-u1",
                  example_id: "ex-u1",
                  trial_number: 1,
                  item_status: "completed",
                  trace_run_id: null,
                  reason: "no_run_id",
                },
                {
                  trace_id: "trace-u2",
                  example_id: "ex-u2",
                  trial_number: 1,
                  item_status: "completed",
                  trace_run_id: "other-run",
                  reason: "other_run",
                },
              ],
              items_with_trace: 2,
              limit: 50,
              offset: 0,
              has_more: false,
            },
          },
        });
      }
      const err = new Error(`Unexpected GET ${url}`);
      err.response = { status: 404 };
      return Promise.reject(err);
    });

    render(
      <TestProviders
        initialEntries={["/dashboard/develop/ds-1?run=run-unjoined"]}
      >
        <ExperimentRunTracesPanel runId="run-unjoined" />
      </TestProviders>,
    );

    await waitFor(() =>
      expect(
        screen.getAllByTestId("experiment-run-trace-not-joined"),
      ).toHaveLength(2),
    );
    expect(
      screen.getByTestId("experiment-run-traces-not-joined"),
    ).toHaveTextContent(/2 recorded traces are not listed/i);
    expect(
      screen.queryByTestId("experiment-run-traces-error"),
    ).not.toBeInTheDocument();
    expect(mockGet).toHaveBeenCalledTimes(1);
    expect(mockGet).toHaveBeenCalledWith(
      "/model-hub/experiment-runs/run-unjoined/traces/?limit=50&offset=0",
      expect.objectContaining({
        signal: expect.any(AbortSignal),
      }),
    );

    cleanup();
    queryClient.clear();
    mockGet.mockReset();

    // 3. Populated state
    mockGet.mockImplementation((url) => {
      if (
        url === "/model-hub/experiment-runs/run-pop/traces/?limit=50&offset=0"
      ) {
        return Promise.resolve({
          data: {
            status: true,
            result: {
              run_id: "run-pop",
              traces: [
                {
                  trace_id: "trace-p1",
                  root_span_id: "root-p1",
                  example_id: "ex-p1",
                  trial_number: 1,
                  item_status: "completed",
                  trace_run_id: "run-pop",
                  project_id: "proj-p1",
                  root_span_name: "experiment.trial",
                  start_time: null,
                  span_count: 4,
                },
              ],
              not_joined: [],
              items_with_trace: 1,
              limit: 50,
              offset: 0,
              has_more: false,
            },
          },
        });
      }
      const err = new Error(`Unexpected GET ${url}`);
      err.response = { status: 404 };
      return Promise.reject(err);
    });

    render(
      <TestProviders initialEntries={["/dashboard/develop/ds-1?run=run-pop"]}>
        <ExperimentRunTracesPanel runId="run-pop" />
      </TestProviders>,
    );

    const rows = await screen.findAllByTestId("experiment-run-trace-row");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveAttribute("data-trace-id", "trace-p1");
    expect(screen.getByRole("link", { name: "trace-p1" })).toHaveAttribute(
      "href",
      "/dashboard/observe/proj-p1/trace/trace-p1",
    );
    expect(
      screen.queryByTestId("experiment-run-traces-error"),
    ).not.toBeInTheDocument();
    expect(mockGet).toHaveBeenCalledTimes(1);
    expect(mockGet).toHaveBeenCalledWith(
      "/model-hub/experiment-runs/run-pop/traces/?limit=50&offset=0",
      expect.objectContaining({
        signal: expect.any(AbortSignal),
      }),
    );
  });

  it("still shows the error state when the traces endpoint itself fails", async () => {
    mockGet.mockRejectedValueOnce(
      Object.assign(new Error("Service Unavailable"), {
        response: { status: 503 },
      }),
    );

    render(
      <TestProviders initialEntries={["/dashboard/develop/ds-1?run=run-err"]}>
        <ExperimentRunTracesPanel runId="run-err" />
      </TestProviders>,
    );

    await waitFor(() =>
      expect(
        screen.getByTestId("experiment-run-traces-error"),
      ).toBeInTheDocument(),
    );
    expect(mockGet).toHaveBeenCalledTimes(1);
    expect(mockGet).toHaveBeenCalledWith(
      "/model-hub/experiment-runs/run-err/traces/?limit=50&offset=0",
      expect.objectContaining({
        signal: expect.any(AbortSignal),
      }),
    );
  });
});
