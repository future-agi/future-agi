// The files table of a knowledge base with more than 20 files had a "select
// all" box that only cleared the ticks: selecting them all needs every file's
// id, which the files read doesn't send (develop_dataset.py
// ExistingKnowledgeBaseView.post). There is no box there now.
import React, { useState } from "react";
import { act } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { APP_CONSTANTS } from "src/utils/constants";

const h = vi.hoisted(() => ({ grid: null, post: null }));

vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: React.forwardRef(function Grid(props, _ref) {
    h.grid = props;
    return null;
  }),
}));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, post: (...args) => h.post(...args) },
  };
});

import SheetTableView from "../sheet-table-view";

const file = (n) => ({
  id: `file-${n}`,
  name: `file-${n}.pdf`,
  file_size: 10,
  status: "Completed",
  updated: "2026-12-20T10:00:00Z",
  updated_by: "Ana",
});
const answer = (total) => ({
  data: {
    status: true,
    result: {
      table_data: Array.from({ length: Math.min(total, 10) }, (_, i) =>
        file(i + 1),
      ),
      last_updated: "2026-12-20T10:00:00Z",
      status: "Completed",
      status_count: 0,
      total_rows: total,
    },
  },
});

const setSelectedFiles = vi.fn();
function Sheet() {
  const [totalRows, setTotalRows] = useState(0);
  const noop = () => {};
  return (
    <SheetTableView
      ref={{ current: null }}
      knowledgeId="kb-1"
      debouncedSearchQuery=""
      totalRows={totalRows}
      setTotalRows={setTotalRows}
      setSelectedFiles={setSelectedFiles}
      setSelectedAll={noop}
      selectedAll={false}
      setExcludingIds={noop}
      setStatus={noop}
      setLastUpdatedDate={noop}
      setIsFetchingData={noop}
      status="Processing"
    />
  );
}

const nodes = [{ displayed: true, isSelected: () => true, data: file(1) }];
const api = {
  forEachNode: (fn) => nodes.forEach(fn),
  selectAll: vi.fn(),
  deselectAll: vi.fn(),
  hideOverlay: vi.fn(),
  showNoRowsOverlay: vi.fn(),
};
const load = async (total) => {
  h.post = vi.fn().mockResolvedValue(answer(total));
  render(<Sheet />);
  await act(async () => {
    await h.grid.serverSideDatasource.getRows({
      request: { startRow: 0, endRow: 10, sortModel: [] },
      success: vi.fn(),
      fail: vi.fn(),
      api,
    });
  });
};
const clickHeader = () =>
  act(() =>
    h.grid.onColumnHeaderClicked({
      column: { colId: APP_CONSTANTS.AG_GRID_SELECTION_COLUMN },
      api,
    }),
  );

beforeEach(() => {
  vi.clearAllMocks();
});

describe("select all files of a knowledge base", () => {
  it("has a box up to 20 files, which selects them", async () => {
    await load(20);
    expect(h.grid.rowSelection.headerCheckbox).toBe(true);
    clickHeader();
    expect(api.selectAll).toHaveBeenCalled();
    expect(setSelectedFiles).toHaveBeenCalledWith([file(1)]);
  });

  it("has no box over 20 files", async () => {
    await load(21);
    expect(h.grid.rowSelection).toEqual({
      mode: "multiRow",
      headerCheckbox: false,
    });
    // A click on the header still never leaves rows ticked without a bar.
    clickHeader();
    expect(api.selectAll).not.toHaveBeenCalled();
    expect(api.deselectAll).toHaveBeenCalled();
    expect(setSelectedFiles).toHaveBeenLastCalledWith([]);
  });
});
