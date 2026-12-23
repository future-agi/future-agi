// Row view Prev/Next knows the same system filters as the grid: the whole
// grid view (row ids, collaboration view, expression), not four toggles. The
// row read itself never sends them (api/develop/row-view.js): it takes column
// ids only and leaves the neighbours to the grid.
import { renderHook } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { createElement } from "react";
import { describe, expect, it, vi } from "vitest";
import useRowNavigation from "../useRowNavigation";
import { systemFilters } from "../../DataGrid/dataGridView";
import { datasetReadFilter } from "../../DevelopFilters/common";

const h = vi.hoisted(() => ({ gridView: null, read: null }));
vi.mock("src/api/develop/row-view", async (importOriginal) => ({
  ...(await importOriginal()),
  useRowInView: (...args) => {
    h.read = args;
    return { data: null, isLoading: false, isError: false, refetch: () => {} };
  },
}));
vi.mock("src/api/develop/dataset-versions", () => ({
  useAsOfVersion: () => ({ isAsOf: false, isLoading: false, version: null }),
}));
vi.mock("../../Versions/versionedSource", () => ({ useAsOfView: () => ({}) }));
vi.mock("src/sections/develop-detail/states", () => ({
  useDevelopFilterStore: (select) => select({ filters: [] }),
  useDevelopSearchStore: (select) => select({ search: "" }),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: null } }),
}));
vi.mock("../../DataGrid/useDataGridView", () => ({
  useDataGridView: () => h.gridView,
}));

const A = "7b1f0c52-3d8e-4a64-9a55-0e2f6d1c8a01";
const B = "c4a9e7d3-52b6-4f08-8e1d-93a7b0f2d612";

describe("row navigation system-filter parity", () => {
  it("hands the grid's row ids, collab view and expression to the row read", () => {
    h.gridView = {
      failedOnly: false,
      failedEvalIds: [],
      splitIds: [],
      cellErrorOnly: false,
      rowIds: [A, B],
      collab: { key: "system:open_comments", value: true },
      expression: "len(input) > 3",
    };
    const wrapper = ({ children }) =>
      createElement(MemoryRouter, null, children);
    const { result } = renderHook(
      () =>
        useRowNavigation({ datasetId: "ds-1", rowId: A, openRow: vi.fn() }),
      { wrapper },
    );
    const expected = systemFilters(h.gridView).map(datasetReadFilter);
    expect(expected).toHaveLength(3);
    expect(result.current.nav.filters).toEqual(expected);
    const ids = (h.read[2].filters ?? []).map((f) => f.column_id);
    expect(ids).toEqual(
      expect.arrayContaining([
        "system:row_ids",
        "system:open_comments",
        "system:expression",
      ]),
    );
  });
});
