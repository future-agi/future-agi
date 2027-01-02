import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "@testing-library/react";
import { render } from "src/utils/test-utils";

// The Issues grid refreshes its first 10-row block every 10s. The refresh
// must read rows from `result.logs.results` (the shape the details endpoint
// returns) and ask for the same page size the grid caches, or the server's
// default page size slices the wrong rows for the block.

const DETAILS_URL = "/monitors/alert-1/details/";

const mocks = vi.hoisted(() => {
  const api = {
    getCacheBlockState: () => ({ 0: {}, 1: {} }),
    getColumnState: () => [],
    getDisplayedRowCount: () => 1,
    getRowNode: (id) => (id === "log-1" ? { id } : undefined),
    applyServerSideTransaction: vi.fn(),
    deselectAll: vi.fn(),
  };
  return {
    api,
    gridRef: { current: { api } },
    alertStore: { openSheetView: "alert-1", handleProjectChange: () => {} },
    filters: {
      activeFilters: [],
      hasValidFilters: false,
      setActiveFilters: () => {},
    },
    sheetView: null,
  };
});

vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: () => null,
  default: () => null,
}));
vi.mock("ag-grid-react", () => ({ AgGridReact: () => null }));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    project: { getAlertDetails: (id) => `/monitors/${id}/details/` },
  },
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/filter", () => ({ ObjectFilterPanel: () => null }));
vi.mock("src/components/ColumnDropdown/ColumnDropdown", () => ({
  default: () => null,
}));
vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => mocks.alertStore,
}));
vi.mock("../store/useAlertSheetFilterStore", () => ({
  useAlertSheetFilterShallow: () => mocks.filters,
}));
vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => mocks.sheetView,
}));

import axios from "src/utils/axios";
import Issues from "../components/AlertsSheetView/Issues";

const noop = () => {};

beforeEach(() => {
  vi.clearAllMocks();
  // Stable references so the refresh callback and its interval are not
  // recreated on every render.
  mocks.sheetView = {
    columnDefs: [],
    columns: [],
    gridRef: mocks.gridRef,
    selectedRows: [],
    selectedAll: false,
    excludingIds: [],
    totalRows: 0,
    searchQuery: "",
    onSearchQueryChange: noop,
    setColumns: noop,
    setColumnDefs: noop,
    setSelectedAll: noop,
    setExcludingIds: noop,
    handleClearSelection: noop,
    setSelectedRows: noop,
    setTotalRows: noop,
    setAlertRuleDetails: noop,
    setGridRef: noop,
    canManageAlerts: true,
  };
  axios.get.mockResolvedValue({
    data: {
      result: {
        logs: {
          results: [{ id: "log-1", resolved: true }],
          metadata: { total_rows: 1 },
        },
      },
    },
  });
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("Alert Issues grid auto-refresh", () => {
  it("updates loaded rows from logs.results and requests one 10-row page", async () => {
    render(<Issues />);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });

    const refreshCalls = () =>
      axios.get.mock.calls.filter(([url]) => url === DETAILS_URL);

    await vi.waitFor(() => {
      expect(refreshCalls()).toHaveLength(1);
      expect(mocks.api.applyServerSideTransaction).toHaveBeenCalledTimes(1);
    });

    expect(mocks.api.applyServerSideTransaction).toHaveBeenCalledWith({
      update: [{ id: "log-1", resolved: true }],
    });

    const params = refreshCalls().map(([, config]) => config.params);
    expect(params.map((p) => p.page_number)).toEqual([0]);
    params.forEach((p) => expect(p.page_size).toBe(10));
  });
});
