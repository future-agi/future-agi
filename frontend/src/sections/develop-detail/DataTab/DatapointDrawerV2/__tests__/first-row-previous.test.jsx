// Opening row 1 (or pressing K from row 2) broke the whole dataset grid: the
// row panel asked the grid for the row before the first one, AG Grid's
// infinite row model made a block before row 0 for it, and the grid read
// `get-dataset-table/?current_page_index=-1`, which the server refuses.
// The real grid runs here, so the block it would make is the real one.
import React from "react";
import PropTypes from "prop-types";
import { act, render, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";

const h = vi.hoisted(() => ({ post: vi.fn(), gridApi: null }));

vi.mock("src/utils/axios", () => ({
  default: { post: h.post, get: vi.fn() },
  endpoints: {
    develop: { getRowData: (id) => `/datasets/${id}/get-row-data/` },
  },
}));
vi.mock("src/launch/launchSwitch", () => ({ isSurfaceShown: () => false }));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  isRealBackend: () => true,
}));
vi.mock("src/sections/develop-detail/states", () => ({
  useDevelopFilterStore: (select) => select({ filters: [] }),
  useDevelopSearchStore: (select) => select({ search: "" }),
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
vi.mock("../../Versions/versionedSource", () => ({ useAsOfView: () => ({}) }));

import useRowNavigation from "../useRowNavigation";

const ROWS = Array.from({ length: 5 }, (_, i) => ({
  row_id: `r${i + 1}`,
  name: `row ${i + 1}`,
}));

const Wrapper = ({ children }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter>{children}</MemoryRouter>
  </QueryClientProvider>
);
Wrapper.propTypes = { children: PropTypes.node };

async function mountGrid() {
  const requested = [];
  // The dataset grid's own data source shape: page = startRow / page size.
  const datasource = {
    getRows: (params) => {
      requested.push(params.request.startRow);
      params.success({ rowData: ROWS, rowCount: ROWS.length });
    },
  };
  render(
    <div style={{ width: 600, height: 400 }}>
      <AgGridReact
        rowModelType="serverSide"
        cacheBlockSize={30}
        columnDefs={[{ field: "name" }]}
        getRowId={({ data }) => data.row_id}
        serverSideDatasource={datasource}
        onGridReady={({ api }) => {
          h.gridApi = api;
        }}
      />
    </div>,
  );
  await waitFor(() => expect(h.gridApi?.getRowNode("r1")).toBeTruthy());
  return requested;
}

const openAt = (rowId) =>
  renderHook(
    () => useRowNavigation({ datasetId: "ds-1", rowId, openRow: vi.fn() }),
    { wrapper: Wrapper },
  );

// dev's get-row-data answers `next` only, so the previous row is the grid's.
const answer = (rowId, next) =>
  h.post.mockResolvedValue({
    data: {
      result: {
        current: { row_id: rowId },
        next: { row_id: next },
        position: { index: 0, total: 5 },
      },
    },
  });

describe("the row panel at the dataset's first row", () => {
  beforeEach(() => {
    h.post.mockReset();
    h.gridApi = null;
  });

  it("asks the grid for no row before row 1 and turns Previous off", async () => {
    const requested = await mountGrid();
    const spy = vi.spyOn(h.gridApi, "getDisplayedRowAtIndex");
    answer("r1", ["r2"]);

    const { result } = openAt("r1");
    await waitFor(() => expect(result.current.loaded).toBe(true));
    act(() => result.current.goPrev());
    await act(async () => {});

    expect(result.current.prevDisabled).toBe(true);
    expect(result.current.nextDisabled).toBe(false);
    spy.mock.calls.forEach(([index]) =>
      expect(index).toBeGreaterThanOrEqual(0),
    );
    expect(Math.min(...requested)).toBe(0);
  });

  it("still goes back from row 2 to row 1", async () => {
    await mountGrid();
    answer("r2", ["r3"]);
    const { result } = openAt("r2");
    await waitFor(() => expect(result.current.loaded).toBe(true));
    expect(result.current.prevDisabled).toBe(false);
  });
});
