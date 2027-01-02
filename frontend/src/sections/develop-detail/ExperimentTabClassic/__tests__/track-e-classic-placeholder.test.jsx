/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => http.get(...args),
      post: (...args) => http.post(...args),
    },
  };
});
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: { expSelected: "expSelected" },
}));
vi.mock("src/api/develop/uploaded-runs", () => ({
  useUploadedRuns: () => ({ runs: [], isLoading: false }),
}));
vi.mock("../UploadedRunsGroup", () => ({ default: () => null }));
vi.mock("../../ExperimentTab/ExperimentTabEmptyState", () => ({
  default: () => <div data-testid="exp-empty" />,
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/data-table", () => ({
  DataTable: ({
    columns,
    data,
    isLoading,
    enableSelection,
    onRowClick,
    onRowSelectionChange,
  }) => {
    const actionsCol = (columns || []).find((c) => c.id === "actions");
    return (
      <div
        data-testid="classic-table"
        data-loading={String(Boolean(isLoading))}
        data-selection-enabled={String(Boolean(enableSelection))}
      >
        {data.map((row) => (
          <div key={row.id} data-testid={`exp-container-${row.id}`}>
            <button
              type="button"
              data-testid={`exp-row-${row.id}`}
              onClick={() => onRowClick?.(row)}
            >
              {row.name}
            </button>
            <button
              type="button"
              data-testid={`exp-select-${row.id}`}
              onClick={() => onRowSelectionChange?.({ [row.id]: true }, [row])}
            >
              Select {row.name}
            </button>
            {actionsCol?.cell
              ? actionsCol.cell({ row: { original: row } })
              : null}
          </div>
        ))}
      </div>
    );
  },
  DataTablePagination: ({ page, onPageChange }) => (
    <button
      type="button"
      data-testid="next-page"
      onClick={() => onPageChange(page + 1)}
    >
      Next page
    </button>
  ),
}));

import ExperimentTab from "../ExperimentTab";

function deferred() {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

function Harness({ setRowSelected }) {
  const navigate = useNavigate();
  return (
    <>
      <button
        type="button"
        data-testid="switch-to-b"
        onClick={() => navigate("/dashboard/develop/dataset-b")}
      >
        Switch B
      </button>
      <ExperimentTab experimentSearch="" setRowSelected={setRowSelected} />
    </>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  http.post.mockResolvedValue({ data: { status: true } });
});
afterEach(() => cleanup());

describe("ExperimentTabClassic placeholderData isolation", () => {
  it("drops Dataset A rows immediately when switching to Dataset B so stale rows cannot be clicked", async () => {
    const pendingB = deferred();
    http.get.mockImplementation((_url, config) => {
      const dsId = config?.params?.dataset_id;
      if (dsId === "dataset-a") {
        return Promise.resolve({
          data: {
            count: 1,
            results: [
              { id: "exp-a1", name: "Dataset A Exp", dataset: "dataset-a" },
            ],
          },
        });
      }
      return pendingB.promise;
    });

    const setRowSelected = vi.fn();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/dashboard/develop/dataset-a"]}>
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={<Harness setRowSelected={setRowSelected} />}
            />
            <Route
              path="/dashboard/develop/experiment/:expId/data"
              element={<div data-testid="opened-exp" />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByTestId("exp-row-exp-a1")).toHaveTextContent(
      "Dataset A Exp",
    );

    // Switch to Dataset B while its fetch is still pending:
    // Dataset A's row MUST NOT remain rendered under Dataset B.
    fireEvent.click(screen.getByTestId("switch-to-b"));

    await waitFor(() =>
      expect(screen.queryByTestId("exp-row-exp-a1")).toBeNull(),
    );
    expect(screen.getByTestId("classic-table")).toHaveAttribute(
      "data-loading",
      "true",
    );

    // Once Dataset B resolves, only Dataset B's row is rendered.
    await act(async () => {
      pendingB.resolve({
        data: {
          count: 1,
          results: [
            { id: "exp-b1", name: "Dataset B Exp", dataset: "dataset-b" },
          ],
        },
      });
    });
    expect(await screen.findByTestId("exp-row-exp-b1")).toHaveTextContent(
      "Dataset B Exp",
    );
  });

  it("keeps placeholder rows on same-dataset pagination but disables row clicks, selection, and real Rerun/Stop actions until fresh page loads", async () => {
    const page2 = deferred();
    http.get.mockImplementation((_url, config) => {
      const page = config?.params?.page;
      if (page === 1) {
        return Promise.resolve({
          data: {
            count: 20,
            results: [
              {
                id: "exp-p1-done",
                name: "Page 1 Completed",
                dataset: "dataset-a",
                status: "Completed",
                models_count: 1,
                eval_templates_count: 1,
              },
              {
                id: "exp-p1-run",
                name: "Page 1 Running",
                dataset: "dataset-a",
                status: "Running",
                models_count: 1,
                eval_templates_count: 1,
              },
            ],
          },
        });
      }
      return page2.promise;
    });

    const setRowSelected = vi.fn();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/dashboard/develop/dataset-a"]}>
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={<Harness setRowSelected={setRowSelected} />}
            />
            <Route
              path="/dashboard/develop/experiment/:expId/data"
              element={<div data-testid="opened-exp" />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(
      await screen.findByTestId("exp-row-exp-p1-done"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("classic-experiment-rerun")).not.toBeDisabled();
    expect(screen.getByTestId("classic-experiment-stop")).not.toBeDisabled();
    setRowSelected.mockClear();

    // Advance to page 2 while request is pending: placeholder rows stay visible,
    // but selection, row clicks, and real Rerun/Stop action buttons are disabled.
    fireEvent.click(screen.getByTestId("next-page"));
    await waitFor(() =>
      expect(screen.getByTestId("classic-table")).toHaveAttribute(
        "data-selection-enabled",
        "false",
      ),
    );
    expect(screen.getByTestId("exp-row-exp-p1-done")).toBeInTheDocument();
    const rerunBtn = screen.getByTestId("classic-experiment-rerun");
    const stopBtn = screen.getByTestId("classic-experiment-stop");
    expect(rerunBtn).toBeDisabled();
    expect(stopBtn).toBeDisabled();
    fireEvent.click(rerunBtn);
    fireEvent.click(stopBtn);
    expect(http.post).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("exp-row-exp-p1-done"));
    expect(screen.queryByTestId("opened-exp")).toBeNull();
    fireEvent.click(screen.getByTestId("exp-select-exp-p1-done"));
    expect(
      setRowSelected.mock.calls.every((call) => call[0]?.length === 0),
    ).toBe(true);

    // Once page 2 resolves, fresh rows and real Rerun/Stop actions are interactive again.
    await act(async () => {
      page2.resolve({
        data: {
          count: 20,
          results: [
            {
              id: "exp-p2-done",
              name: "Page 2 Completed",
              dataset: "dataset-a",
              status: "Completed",
              models_count: 1,
              eval_templates_count: 1,
            },
            {
              id: "exp-p2-run",
              name: "Page 2 Running",
              dataset: "dataset-a",
              status: "Running",
              models_count: 1,
              eval_templates_count: 1,
            },
          ],
        },
      });
    });
    expect(
      await screen.findByTestId("exp-row-exp-p2-done"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("classic-table")).toHaveAttribute(
      "data-selection-enabled",
      "true",
    );
    const freshRerunBtn = screen.getByTestId("classic-experiment-rerun");
    const freshStopBtn = screen.getByTestId("classic-experiment-stop");
    expect(freshRerunBtn).not.toBeDisabled();
    expect(freshStopBtn).not.toBeDisabled();

    fireEvent.click(freshRerunBtn);
    fireEvent.click(freshStopBtn);
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(2));
    expect(
      http.post.mock.calls.some(([, body]) =>
        body?.experiment_ids?.includes("exp-p2-done"),
      ),
    ).toBe(true);
    expect(
      http.post.mock.calls.some(([url]) =>
        String(url).includes("exp-p2-run"),
      ),
    ).toBe(true);

    fireEvent.click(screen.getByTestId("exp-row-exp-p2-done"));
    expect(await screen.findByTestId("opened-exp")).toBeInTheDocument();
  });
});
