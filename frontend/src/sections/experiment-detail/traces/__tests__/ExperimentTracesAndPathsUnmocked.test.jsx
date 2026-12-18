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
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { mockGet, mockPost } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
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

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "admin" }),
}));

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

import * as generatedApi from "src/generated/api-contracts/api";
import { endpoints } from "src/utils/axios";
import { useExperimentRunHeader } from "src/api/develop/experiment-run-traces";
import PathsView from "src/sections/experiment-detail/paths/PathsView";
import TracesView from "src/sections/experiment-detail/traces/TracesView";

let queryClient;

function TestProviders({ children, initialEntries = ["/dashboard/develop/experiment/exp-1/paths"] }) {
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
  mockGet.mockResolvedValue({ data: { result: { results: [] } } });
});

afterEach(() => {
  cleanup();
  queryClient.clear();
});

describe("Unmocked PathsView + r4.js + axios endpoints", () => {
  it("renders PathsView cleanly without throwing when endpoints.develop.r4.runPaths is absent on dev", async () => {
    expect(endpoints.develop.r4.runPaths).toBeUndefined();

    render(
      <TestProviders initialEntries={["/dashboard/develop/experiment/exp-1/paths"]}>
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
    expect(screen.getByRole("link", { name: /Open Matrix/i })).toBeInTheDocument();

    const pathsCalls = mockGet.mock.calls.filter(([url]) =>
      String(url).includes("/paths"),
    );
    expect(pathsCalls).toHaveLength(0);
  });

  it("falls back cleanly to unsupported state when a configured runPaths endpoint returns 404", async () => {
    endpoints.develop.r4.runPaths = (runId) =>
      `/model-hub/r4/runs/${encodeURIComponent(String(runId))}/paths/`;

    mockGet.mockImplementation((url) => {
      if (String(url).includes("/paths/")) {
        const err = new Error("Not Found");
        err.response = { status: 404 };
        return Promise.reject(err);
      }
      return Promise.resolve({ data: { result: { results: [] } } });
    });

    try {
      render(
        <TestProviders initialEntries={["/dashboard/develop/experiment/exp-1/paths"]}>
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
    } finally {
      delete endpoints.develop.r4.runPaths;
    }
  });
});

describe("Unmocked TracesView + experiment-run-traces.js + axios endpoints", () => {
  it("invokes real /model-hub/experiment-runs/{run_id}/traces/ fallback and renders empty and unjoined states cleanly", async () => {
    expect(generatedApi.experimentRunTracesList).toBeUndefined();
    expect(generatedApi.experimentRunRead).toBeUndefined();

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
      <TestProviders initialEntries={["/dashboard/develop/experiment/exp-1/traces"]}>
        <TracesView experimentId="exp-1" runId="run-1" />
      </TestProviders>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("run-traces-empty")).toHaveTextContent(
        /No traces were recorded for this run/i,
      ),
    );
    expect(mockGet).toHaveBeenCalledWith(
      "/model-hub/experiment-runs/run-1/traces/",
      expect.objectContaining({
        params: { limit: 100, offset: 0 },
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
      <TestProviders initialEntries={["/dashboard/develop/experiment/exp-1/traces"]}>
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
    mockGet.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          run_id: "run-3",
          traces: [
            {
              trace_id: "trace-ok-1",
              project_id: "proj-1",
              example_id: "ex-1",
              row_order: 1,
              trial_number: 1,
              item_status: "completed",
              duration_ms: 1250,
              total_tokens: 150,
              cost_usd: 0.012,
              first_error: null,
            },
            {
              trace_id: "trace-err-2",
              project_id: "proj-1",
              example_id: "ex-2",
              row_order: 2,
              trial_number: 1,
              item_status: "failed",
              duration_ms: 340,
              total_tokens: 20,
              cost_usd: 0.001,
              first_error: "Provider timeout",
            },
          ],
          not_joined: [],
          items_with_trace: 2,
          limit: 100,
          offset: 0,
          has_more: false,
        },
      },
    });

    render(
      <TestProviders initialEntries={["/dashboard/develop/experiment/exp-1/traces"]}>
        <TracesView experimentId="exp-1" runId="run-3" />
      </TestProviders>,
    );

    const rows = await screen.findAllByTestId("run-trace-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveAttribute("data-trace-id", "trace-ok-1");
    expect(rows[1]).toHaveAttribute("data-trace-id", "trace-err-2");
    expect(screen.getByTestId("run-traces-summary")).toHaveTextContent(
      /2 traces.*1 error/i,
    );
    expect(rows[0]).toHaveTextContent("ok");
    expect(rows[1]).toHaveTextContent("error");
  });

  it("reads run header via real /model-hub/experiment-runs/{run_id}/ fallback without throwing", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          id: "run-9",
          label: "#9",
          metadata: { name: "Prompt A" },
        },
      },
    });

    const { result } = renderHook(() => useExperimentRunHeader("run-9"), {
      wrapper: ({ children }) => <TestProviders>{children}</TestProviders>,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockGet).toHaveBeenCalledWith(
      "/model-hub/experiment-runs/run-9/",
      expect.anything(),
    );
    expect(result.current.data).toEqual({
      id: "run-9",
      label: "#9",
      metadata: { name: "Prompt A" },
    });
  });
});
