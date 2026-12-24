/* eslint-disable react/prop-types */
import React from "react";
import { act, fireEvent, renderHook, screen, waitFor } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  post: vi.fn(),
  filters: [],
  search: "",
  columnState: [],
  gridApi: null,
}));

vi.mock("src/utils/axios", () => ({
  default: { post: h.post, get: vi.fn() },
  endpoints: {
    develop: {
      getRowData: (id) => `/datasets/${id}/get-row-data/`,
      getDatasetDetail: (id) => `/datasets/${id}/table/`,
    },
  },
}));
vi.mock("src/launch/launchSwitch", () => ({ isSurfaceShown: () => false }));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  isRealBackend: () => true,
}));
vi.mock("src/sections/develop-detail/states", () => ({
  useDevelopFilterStore: (select) => select({ filters: h.filters }),
  useDevelopSearchStore: (select) => select({ search: h.search }),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: h.gridApi } }),
}));
vi.mock("../../DataGrid/useDataGridView", () => ({
  useDataGridView: () => ({
    failedOnly: false,
    failedEvalIds: [],
    splitIds: [],
    cellErrorOnly: false,
    rowIds: [],
    collab: null,
    expression: "",
  }),
}));
vi.mock("src/api/develop/dataset-versions", () => ({
  useAsOfVersion: () => ({ isAsOf: false, isLoading: false, version: null }),
  parseVersionParam: () => null,
}));
vi.mock("../../Versions/versionedSource", () => ({
  useAsOfView: () => ({}),
}));

import useRowNavigation from "../useRowNavigation";
import RowViewBody from "../RowViewBody";
import { transformFilter } from "../../DevelopFilters/common";

function makeClient() {
  return new QueryClient();
}

function makeWrapper(client) {
  return function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>
        <MemoryRouter>{children}</MemoryRouter>
      </QueryClientProvider>
    );
  };
}

describe("Row view navigation context, retry and timer cleanup", () => {
  beforeEach(() => {
    h.post.mockReset();
    h.filters = [];
    h.search = "";
    h.columnState = [];
    h.gridApi = {
      getColumnState: () => h.columnState,
      getRowNode: () => ({ rowIndex: 0, data: { row_id: "r1" } }),
      getDisplayedRowAtIndex: () => null,
      getDisplayedRowCount: () => 5,
      ensureNodeVisible: vi.fn(),
      ensureIndexVisible: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      getFocusedCell: () => null,
    };
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("sends active filters, search and primary active sort to get-row-data", async () => {
    const storeFilter = {
      columnId: "col-a",
      filterConfig: { filterType: "text", filterOp: "equals", filterValue: "foo" },
    };
    h.filters = [storeFilter];
    h.search = "needle";
    h.columnState = [
      { colId: "column-name", sort: null, sortIndex: null },
      { colId: "column-score", sort: "desc", sortIndex: 0 },
    ];
    h.post.mockResolvedValue({
      data: {
        result: {
          current: { row_id: "r1" },
          next: { row_id: ["r2"] },
          position: { index: 0, total: 5 },
        },
      },
    });

    const client = makeClient();
    renderHook(
      () =>
        useRowNavigation({
          datasetId: "ds-1",
          rowId: "r1",
          openRow: vi.fn(),
        }),
      { wrapper: makeWrapper(client) },
    );

    await waitFor(() => expect(h.post).toHaveBeenCalled());
    expect(h.post).toHaveBeenCalledWith("/datasets/ds-1/get-row-data/", {
      row_id: "r1",
      filters: [transformFilter(storeFilter)],
      sort: [{ column_id: "column-score", type: "descending" }],
      search: { key: "needle", type: ["text", "image", "audio"] },
    });
  });

  it("uses grid neighbour navigation on multi-sort and sends the scalar sort key", async () => {
    h.columnState = [
      { colId: "col-latency", sort: "asc", sortIndex: 1 },
      { colId: "col-score", sort: "desc", sortIndex: 0 },
    ];
    h.post.mockResolvedValue({
      data: {
        result: {
          current: { row_id: "r1" },
          next: { row_id: ["r-scalar"] },
        },
      },
    });
    const openRow = vi.fn();
    const client = makeClient();
    const { result } = renderHook(
      () =>
        useRowNavigation({
          datasetId: "ds-1",
          rowId: "r1",
          openRow,
        }),
      { wrapper: makeWrapper(client) },
    );

    await waitFor(() => expect(h.post).toHaveBeenCalled());
    expect(result.current.nav.useGridNavigation).toBe(true);
    expect(h.post.mock.calls[0][1].sort).toEqual([
      { column_id: "col-latency", type: "ascending" },
    ]);

    act(() => {
      result.current.goNext();
    });
    expect(openRow).not.toHaveBeenCalledWith("r-scalar", expect.anything());
    expect(h.gridApi.ensureIndexVisible).toHaveBeenCalledWith(1, "middle");
  });

  it.each([
    ["before the first row", 0, 5, "prevDisabled"],
    ["after the last row", 4, 5, "nextDisabled"],
  ])("never asks the grid for a row %s", async (_name, rowIndex, count, off) => {
    // The grid's infinite row model loads page -1 for index -1.
    const displayed = vi.fn((index) => ({ data: { row_id: `r-${index}` } }));
    Object.assign(h.gridApi, {
      getRowNode: () => ({ rowIndex, data: { row_id: "r1" } }),
      getDisplayedRowAtIndex: displayed,
      getDisplayedRowCount: () => count,
    });
    // A server that sends no neighbours leaves both sides to the grid.
    h.post.mockResolvedValue({
      data: { result: { current: { row_id: "r1" } } },
    });
    const { result } = renderHook(
      () =>
        useRowNavigation({ datasetId: "ds-1", rowId: "r1", openRow: vi.fn() }),
      { wrapper: makeWrapper(makeClient()) },
    );
    expect(result.current[off]).toBe(true);
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect(result.current[off]).toBe(true);
    const asked = displayed.mock.calls.map(([index]) => index);
    expect(asked.length).toBeGreaterThan(0);
    expect(asked.filter((index) => index < 0 || index >= count)).toEqual([]);
  });

  it("does not auto-retry failed row reads and retries once per user click", async () => {
    h.post
      .mockRejectedValueOnce(new Error("network down"))
      .mockResolvedValueOnce({
        data: { result: { current: { row_id: "r1" }, next: { row_id: ["r2"] } } },
      });

    const client = makeClient();
    const { result } = renderHook(
      () =>
        useRowNavigation({
          datasetId: "ds-1",
          rowId: "r1",
          openRow: vi.fn(),
        }),
      { wrapper: makeWrapper(client) },
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(h.post).toHaveBeenCalledTimes(1);

    render(
      <QueryClientProvider client={client}>
        <RowViewBody
          datasetId="ds-1"
          rowId="r1"
          row={result.current.row}
          nav={result.current}
          model={{ input: [], expected: [], metadata: [], noRole: [], outputs: [], human: [] }}
          tab="fields"
          setTab={vi.fn()}
          view={{}}
          edit={{}}
          actions={{}}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load this row");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(2));
  });

  it("clears pending scroll timers when unmounted before the delay elapses", () => {
    vi.useFakeTimers();
    h.post.mockResolvedValue({
      data: { result: { current: { row_id: "r1" }, next: { row_id: [] } } },
    });
    const client = makeClient();
    const { unmount } = renderHook(
      () =>
        useRowNavigation({
          datasetId: "ds-1",
          rowId: "r1",
          openRow: vi.fn(),
        }),
      { wrapper: makeWrapper(client) },
    );

    unmount();
    vi.advanceTimersByTime(200);
    expect(h.gridApi.ensureNodeVisible).not.toHaveBeenCalled();
  });
});
