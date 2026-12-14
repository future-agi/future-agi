/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import NotFoundView from "src/sections/error/not-found-view";
import DatasetOptimizationResultGrid from "src/sections/develop-detail/DatasetOptimization/DatasetOptimizationResultGrid";
import DatasetOptimizationResultProvider from "src/sections/develop-detail/DatasetOptimization/context/DatasetOptimizationResultProvider";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  lastGridProps: null,
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mocks.get(...args),
  },
  endpoints: {
    develop: {
      datasetOptimization: {
        detail: (id) => `/model-hub/dataset-optimization/${id}/`,
      },
    },
  },
}));

vi.mock("ag-grid-react", () => ({
  AgGridReact: (props) => {
    mocks.lastGridProps = props;
    const rows = props.rowData || [];
    return (
      <div data-testid="results-grid" data-row-count={rows.length}>
        {rows.map((row) => (
          <button
            key={row.id}
            type="button"
            data-testid={`results-grid-row-${row.id}`}
            onClick={() => props.onCellClicked?.({ data: row })}
          >
            {row.trial} — {row.prompt}
          </button>
        ))}
      </div>
    );
  },
}));

describe("internal-ref unmocked 404 view and ResultsGrid behavior", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.lastGridProps = null;
  });

  it("renders unmocked NotFoundView 404 page with status and Back to home link", () => {
    render(<NotFoundView />);

    expect(screen.getByText("404")).toBeInTheDocument();
    expect(screen.getByText("Lost in deep space")).toBeInTheDocument();
    expect(screen.getByText(/Route not found/i)).toBeInTheDocument();
    const homeLink = screen.getByRole("link", { name: /Back to home/i });
    expect(homeLink).toHaveAttribute("href", "/");
  });

  it("renders ResultsGrid rows and fires onTrialClick when selecting a row", async () => {
    mocks.get.mockResolvedValue({
      data: {
        result: {
          column_config: [
            { id: "trial", name: "Trial" },
            { id: "prompt", name: "Prompt" },
            { id: "eval_1", name: "Accuracy" },
          ],
          table: [
            {
              id: "trial-1",
              trial: "Trial 1",
              prompt: "Summarize cleanly",
              eval_scores: { eval_1: { score: 0.92, percentage_change: 5 } },
            },
            {
              id: "trial-2",
              trial: "Trial 2",
              prompt: "Summarize concisely",
              eval_scores: { eval_1: { score: 0.88, percentage_change: -2 } },
            },
          ],
        },
      },
    });
    const onTrialClick = vi.fn();
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={qc}>
        <DatasetOptimizationResultProvider>
          <DatasetOptimizationResultGrid
            optimizationId="opt-1"
            onTrialClick={onTrialClick}
          />
        </DatasetOptimizationResultProvider>
      </QueryClientProvider>,
    );

    const rowBtn = await screen.findByTestId("results-grid-row-trial-1");
    expect(rowBtn).toHaveTextContent("Trial 1 — Summarize cleanly");
    fireEvent.click(rowBtn);
    expect(onTrialClick).toHaveBeenCalledWith("trial-1");
    expect(mocks.lastGridProps.columnDefs).toHaveLength(3);
  });

  it("handles HTTP 404 on ResultsGrid detail fetch cleanly without crashing", async () => {
    mocks.get.mockRejectedValue(
      Object.assign(new Error("Request failed with status code 404"), {
        response: { status: 404, data: { detail: "Not found." } },
      }),
    );
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={qc}>
        <DatasetOptimizationResultProvider>
          <DatasetOptimizationResultGrid
            optimizationId="opt-missing-404"
            onTrialClick={vi.fn()}
          />
        </DatasetOptimizationResultProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(mocks.get).toHaveBeenCalledWith(
        "/model-hub/dataset-optimization/opt-missing-404/",
      );
    });
    expect(screen.getByTestId("results-grid")).toHaveAttribute(
      "data-row-count",
      "0",
    );
  });
});
