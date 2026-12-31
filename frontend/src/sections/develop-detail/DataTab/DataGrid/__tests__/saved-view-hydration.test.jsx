import { renderHook } from "@testing-library/react";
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
    setServerSideSelectionState: vi.fn(),
    deselectAll: vi.fn(),
  };
  const selection = { selectAll: false, toggledNodes: [] };
  const setSelectionState = vi.fn((patch) => Object.assign(selection, patch));
  return {
    grid,
    api,
    selection,
    setSelectionState,
    patch: vi.fn(),
    search: vi.fn(),
    params: vi.fn(),
  };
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
  // A view that changes the filters clears Select-All (preserving explicit ticks).
  useDevelopSelectedRowsStore: {
    setState: (...args) => mocks.setSelectionState(...args),
    getState: () => ({
      ...mocks.selection,
      resetSelectedRows: vi.fn(),
    }),
  },
}));

const sort = [{ colId: "saved-column", sort: "desc" }];
beforeEach(() => {
  vi.clearAllMocks();
  mocks.selection.selectAll = false;
  mocks.selection.toggledNodes = [];
  mocks.grid.readyAt = 1;
  mocks.api.getColumns.mockReturnValue([]);
  mocks.api.applyColumnState.mockReturnValue(false);
  mocks.params.mockReturnValue([
    new URLSearchParams({
      grid_view: JSON.stringify({ q: "", density: "tall", filters: [], sort }),
    }),
    vi.fn(),
  ]);
});

describe("saved grid link hydration", () => {
  it("waits for async columns before marking the link as applied", () => {
    const { rerender } = renderHook(() => useDataToolbarView("dataset"));
    expect(mocks.grid.setSort).not.toHaveBeenCalled();
    expect(mocks.patch).not.toHaveBeenCalled();

    mocks.grid.readyAt = 2;
    mocks.api.getColumns.mockReturnValue([{ getColId: () => "saved-column" }]);
    mocks.api.applyColumnState.mockReturnValue(true);
    rerender();
    expect(mocks.api.applyColumnState).toHaveBeenCalledWith({
      state: [{ colId: "saved-column", sort: "desc", sortIndex: 0 }],
      defaultState: { sort: null, sortIndex: null },
    });
    expect(mocks.grid.setSort).toHaveBeenCalledWith(sort);
    expect(mocks.patch).toHaveBeenCalledTimes(1);
    rerender();
    expect(mocks.patch).toHaveBeenCalledTimes(1);
  });

  it("preserves explicit ticks on non-search saved-view filter changes while clearing Select-All and search selections", () => {
    mocks.params.mockReturnValue([new URLSearchParams(), vi.fn()]);
    const { result } = renderHook(() => useDataToolbarView("dataset"));

    // Explicit ticks survive non-search saved-view filter changes.
    mocks.selection.selectAll = false;
    mocks.selection.toggledNodes = ["r1"];
    result.current.applyView({ failed: true });
    expect(mocks.setSelectionState).not.toHaveBeenCalled();
    expect(mocks.api.setServerSideSelectionState).not.toHaveBeenCalled();
    expect(mocks.api.deselectAll).not.toHaveBeenCalled();

    // Select-All + exclusions are cleared on saved-view filter change.
    mocks.selection.selectAll = true;
    mocks.selection.toggledNodes = ["r2"];
    result.current.applyView({ failed: true });
    expect(mocks.api.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
    expect(mocks.api.deselectAll).toHaveBeenCalledTimes(1);
    expect(mocks.setSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });

    // Changing search clears explicit row ids too (W5-A-002).
    mocks.setSelectionState.mockClear();
    mocks.api.setServerSideSelectionState.mockClear();
    mocks.api.deselectAll.mockClear();
    mocks.selection.selectAll = false;
    mocks.selection.toggledNodes = ["r1"];
    result.current.setSearchExtended("beta");
    expect(mocks.api.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
    expect(mocks.api.deselectAll).toHaveBeenCalledTimes(1);
    expect(mocks.setSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });

    // Select-All + exclusions are also cleared on search change.
    mocks.setSelectionState.mockClear();
    mocks.api.setServerSideSelectionState.mockClear();
    mocks.api.deselectAll.mockClear();
    mocks.selection.selectAll = true;
    mocks.selection.toggledNodes = ["r3"];
    result.current.setSearchExtended("gamma");
    expect(mocks.api.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
    expect(mocks.api.deselectAll).toHaveBeenCalledTimes(1);
    expect(mocks.setSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
  });
});
