import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import TaskUsageTab from "../TaskUsageTab";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  chart: vi.fn(() => null),
  table: vi.fn(() => null),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    project: { getEvalTaskUsage: () => "/tracer/eval-task/get_usage/" },
  },
}));
vi.mock("src/sections/evals/components/UsageChart", () => ({
  default: mocks.chart,
}));
vi.mock("src/components/data-table", () => ({
  DataTable: mocks.table,
  DataTablePagination: ({ page, onPageChange }) => (
    <div>
      <span data-testid="current-page">{page}</span>
      <button type="button" onClick={() => onPageChange(0)}>
        First Page
      </button>
      <button type="button" onClick={() => onPageChange(1)}>
        Next Page
      </button>
    </div>
  ),
}));
vi.mock("../TaskRunTraceDrawer", () => ({ default: () => null }));
vi.mock("@monaco-editor/react", () => ({ default: () => null }));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("src/sections/develop-detail/DataTab/common", () => ({
  parsePythonReprIfNeeded: (value) => value,
}));

describe("TaskUsageTab pagination window pinning and page clamping", () => {
  let queryClient;

  beforeEach(() => {
    vi.clearAllMocks();
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity } },
    });
  });

  afterEach(() => queryClient.clear());

  it("pins the preset window when paging past page 1 and resets on page 1", async () => {
    const newestAt = "2026-12-23T10:00:00.000Z";
    const expectedEnd = new Date(Date.parse(newestAt) + 1).toISOString();
    const expectedStart = new Date(
      Date.parse(newestAt) + 1 - 30 * 24 * 60 * 60 * 1000,
    ).toISOString();

    mocks.get.mockImplementation(async (_url, { params }) => ({
      data: {
        result: {
          stats: { runs_period: 60 },
          chart: [],
          evals: [],
          logs: {
            results: [{ id: `run-p${params.page}`, created_at: newestAt }],
            count: 60,
            current_page: params.page,
            total_pages: 2,
            has_more: params.page === 1,
          },
        },
      },
    }));

    render(
      <QueryClientProvider client={queryClient}>
        <TaskUsageTab taskId="task-1" />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
    await screen.findByText(/60 total runs/i);
    const initialLogCall = mocks.get.mock.calls.find(
      ([, options]) => options.params.include_summary === false,
    );
    expect(initialLogCall[1].params).not.toHaveProperty("start_date");
    expect(initialLogCall[1].params).not.toHaveProperty("end_date");

    mocks.get.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Next Page" }));

    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(1));
    expect(mocks.get.mock.calls[0][1].params).toMatchObject({
      page: 2,
      include_summary: false,
      start_date: expectedStart,
      end_date: expectedEnd,
    });

    mocks.get.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "First Page" }));
    await waitFor(() =>
      expect(screen.getByTestId("current-page")).toHaveTextContent("0"),
    );
  });

  it("clamps local page state when the backend returns an earlier current_page", async () => {
    mocks.get.mockImplementation(async (_url, { params }) => ({
      data: {
        result: {
          stats: { runs_period: 10 },
          chart: [],
          evals: [],
          logs: {
            results: [
              { id: "run-1", created_at: "2026-12-23T10:00:00.000Z" },
            ],
            count: 10,
            current_page: 1,
            total_pages: 1,
            has_more: false,
          },
        },
      },
    }));

    render(
      <QueryClientProvider client={queryClient}>
        <TaskUsageTab taskId="task-1" />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(2));
    await screen.findByText(/10 total runs/i);
    fireEvent.click(screen.getByRole("button", { name: "Next Page" }));

    await waitFor(() =>
      expect(screen.getByTestId("current-page")).toHaveTextContent("0"),
    );
  });
});
