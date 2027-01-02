import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import useDataToolbarView from "../useDataToolbarView";

const mocks = vi.hoisted(() => {
  const grid = {
    readyAt: 1,
    setSort: vi.fn(),
    setFailedOnly: vi.fn(),
    setFailedEvals: vi.fn(),
    setDensity: vi.fn(),
    setExpression: vi.fn(),
    setStatuses: vi.fn(),
    setTags: vi.fn(),
  };
  const api = {
    getColumns: vi.fn(),
    applyColumnState: vi.fn(),
    onFilterChanged: vi.fn(),
  };
  return { grid, api, patch: vi.fn(), search: vi.fn(), params: vi.fn() };
});

vi.mock("src/launch/launchSwitch", () => ({ isSurfaceShown: () => true }));
vi.mock("lodash", () => ({ default: { debounce: (fn) => fn } }));
vi.mock("react-router-dom", () => ({ useSearchParams: () => mocks.params() }));
vi.mock("../useDataGridView", () => ({ useDataGridView: () => mocks.grid }));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, mocks.patch],
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: mocks.api } }),
}));
vi.mock("../../../states", () => ({
  useDevelopSearchStore: () => ({ search: "", setSearch: mocks.search }),
  useDevelopFilterStoreShallow: () => ({ filters: [] }),
  useDevelopFilterStore: {
    getState: () => ({ resetFilters: vi.fn(), setFilters: vi.fn() }),
  },
  // A view that changes the filters clears the row selection.
  useDevelopSelectedRowsStore: {
    setState: vi.fn(),
    getState: () => ({ resetSelectedRows: vi.fn() }),
  },
}));

const sort = [{ colId: "saved-column", sort: "desc" }];
const sharedView = { q: "", density: "compact", filters: [], sort };
const sortCalls = () =>
  mocks.api.applyColumnState.mock.calls.filter(([arg]) =>
    arg?.state?.some((column) => column.sort),
  );

beforeEach(() => {
  vi.clearAllMocks();
  mocks.grid.readyAt = 1;
  mocks.api.getColumns.mockReturnValue([]);
  mocks.api.applyColumnState.mockReturnValue(false);
  mocks.params.mockReturnValue([new URLSearchParams(), vi.fn()]);
});

describe("a saved view opened from the View menu", () => {
  it("keeps its sort until the grid's columns have loaded", () => {
    // A member opening the page and picking a shared view straight away: the
    // dataset's column definitions have not reached the grid yet.
    const { result, rerender } = renderHook(() =>
      useDataToolbarView("dataset"),
    );
    act(() => result.current.applyView(sharedView));
    expect(mocks.grid.setSort).toHaveBeenCalledWith(sort);
    // The grid dropped the sort: its column was unknown when it was applied.
    mocks.api.applyColumnState.mockClear();

    mocks.grid.readyAt = 2;
    mocks.api.getColumns.mockReturnValue([{ getColId: () => "saved-column" }]);
    mocks.api.applyColumnState.mockReturnValue(true);
    rerender();
    expect(sortCalls()).toHaveLength(1);
    expect(sortCalls()[0][0]).toEqual({
      state: [{ colId: "saved-column", sort: "desc", sortIndex: 0 }],
      defaultState: { sort: null, sortIndex: null },
    });
    rerender();
    expect(sortCalls()).toHaveLength(1);
  });

  it("does not re-apply a sort the user replaced meanwhile", () => {
    const { result, rerender } = renderHook(() =>
      useDataToolbarView("dataset"),
    );
    act(() => result.current.applyView(sharedView));
    act(() => result.current.applyView({}));
    mocks.grid.readyAt = 2;
    mocks.api.getColumns.mockReturnValue([{ getColId: () => "saved-column" }]);
    mocks.api.applyColumnState.mockReturnValue(true);
    mocks.api.applyColumnState.mockClear();
    rerender();
    expect(sortCalls()).toHaveLength(0);
  });
});
