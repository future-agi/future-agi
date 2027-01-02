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

const http = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: (...args) => http.get(...args) },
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
vi.mock("../classicExperimentColumns", () => ({
  PAGE_SIZE: 10,
  REFRESH_STATUSES: new Set(),
  classicExperimentPath: (row, ds) => `/exp/${ds}/${row.id}`,
  useClassicExperimentColumns: () => [{ id: "name", accessorKey: "name" }],
}));
vi.mock("src/components/data-table", () => ({
  DataTable: ({
    data,
    isLoading,
    enableSelection,
    onRowClick,
    onRowSelectionChange,
  }) => (
    <div
      data-testid="classic-table"
      data-loading={String(Boolean(isLoading))}
      data-selection-enabled={String(Boolean(enableSelection))}
    >
      {data.map((row) => (
        <div key={row.id}>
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
        </div>
      ))}
    </div>
  ),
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
              path="/exp/:ds/:expId"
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

  it("keeps placeholder rows on same-dataset pagination but disables row clicks and selection until fresh page loads", async () => {
    const page2 = deferred();
    http.get.mockImplementation((_url, config) => {
      const page = config?.params?.page;
      if (page === 1) {
        return Promise.resolve({
          data: {
            count: 20,
            results: [
              { id: "exp-p1", name: "Page 1 Exp", dataset: "dataset-a" },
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
              path="/exp/:ds/:expId"
              element={<div data-testid="opened-exp" />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByTestId("exp-row-exp-p1")).toBeInTheDocument();
    setRowSelected.mockClear();

    // Advance to page 2 while request is pending: placeholder row stays visible,
    // but selection and row click actions are disabled.
    fireEvent.click(screen.getByTestId("next-page"));
    await waitFor(() =>
      expect(screen.getByTestId("classic-table")).toHaveAttribute(
        "data-selection-enabled",
        "false",
      ),
    );
    expect(screen.getByTestId("exp-row-exp-p1")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("exp-row-exp-p1"));
    expect(screen.queryByTestId("opened-exp")).toBeNull();
    fireEvent.click(screen.getByTestId("exp-select-exp-p1"));
    expect(
      setRowSelected.mock.calls.every((call) => call[0]?.length === 0),
    ).toBe(true);

    // Once page 2 resolves, fresh row is interactive again.
    await act(async () => {
      page2.resolve({
        data: {
          count: 20,
          results: [
            { id: "exp-p2", name: "Page 2 Exp", dataset: "dataset-a" },
          ],
        },
      });
    });
    expect(await screen.findByTestId("exp-row-exp-p2")).toBeInTheDocument();
    expect(screen.getByTestId("classic-table")).toHaveAttribute(
      "data-selection-enabled",
      "true",
    );
    fireEvent.click(screen.getByTestId("exp-row-exp-p2"));
    expect(await screen.findByTestId("opened-exp")).toBeInTheDocument();
  });
});
