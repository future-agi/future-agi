import { describe, expect, it, vi } from "vitest";
import {
  createGridState,
  installServerSideApi,
  isUnloadedRow,
  toCommunityColDef,
  toCommunityGridOptions,
  toInfiniteDatasource,
} from "../communityCompat";

const identity = (value) => value;
const translateOptions = {
  datasource: (ds) => ({ adapted: ds }),
  columns: (defs) => defs.map((d) => ({ ...d, translated: true })),
  column: (def) => ({ ...def, translated: true }),
};

describe("toInfiniteDatasource", () => {
  const infiniteParams = (overrides = {}) => ({
    startRow: 0,
    endRow: 50,
    sortModel: [{ colId: "name", sort: "asc" }],
    filterModel: {},
    successCallback: vi.fn(),
    failCallback: vi.fn(),
    api: { id: "api" },
    context: { scope: "ctx" },
    ...overrides,
  });

  it("hands the server-side datasource a server-side request", () => {
    const getRows = vi.fn();
    const params = infiniteParams();
    toInfiniteDatasource({ getRows }).getRows(params);
    expect(getRows).toHaveBeenCalledTimes(1);
    const [ssParams] = getRows.mock.calls[0];
    expect(ssParams.api).toBe(params.api);
    expect(ssParams.context).toBe(params.context);
    expect(ssParams.request).toEqual({
      startRow: 0,
      endRow: 50,
      sortModel: [{ colId: "name", sort: "asc" }],
      filterModel: {},
      rowGroupCols: [],
      valueCols: [],
      pivotCols: [],
      pivotMode: false,
      groupKeys: [],
    });
  });

  it("passes rowCount as the last row", () => {
    const params = infiniteParams();
    toInfiniteDatasource({
      getRows: (p) => p.success({ rowData: [{ id: 1 }], rowCount: 1234 }),
    }).getRows(params);
    expect(params.successCallback).toHaveBeenCalledWith([{ id: 1 }], 1234);
  });

  it("never requests the block before row 1", () => {
    const getRows = vi.fn();
    const beforeLoad = vi.fn();
    const params = infiniteParams({ startRow: -30, endRow: 0 });
    toInfiniteDatasource({ getRows }, { beforeLoad }).getRows(params);
    expect(getRows).not.toHaveBeenCalled();
    expect(beforeLoad).not.toHaveBeenCalled();
    // No last row: the count of the real rows is left alone.
    expect(params.successCallback).toHaveBeenCalledWith([], undefined);
    expect(params.failCallback).not.toHaveBeenCalled();
  });

  it("ends the rows at a short block when the count is unknown", () => {
    const params = infiniteParams({ startRow: 50, endRow: 100 });
    toInfiniteDatasource({
      getRows: (p) => p.success({ rowData: [{ id: 51 }, { id: 52 }] }),
    }).getRows(params);
    expect(params.successCallback).toHaveBeenCalledWith(
      [{ id: 51 }, { id: 52 }],
      52,
    );
  });

  it("keeps the end open after a full block with no count", () => {
    const params = infiniteParams({ startRow: 0, endRow: 2 });
    toInfiniteDatasource({
      getRows: (p) => p.success({ rowData: [{ id: 1 }, { id: 2 }] }),
    }).getRows(params);
    expect(params.successCallback).toHaveBeenCalledWith(
      [{ id: 1 }, { id: 2 }],
      undefined,
    );
  });

  it("reports a failed load and forwards loadToken to onFail", () => {
    const onLoadStart = vi.fn(() => 7);
    const onFail = vi.fn();
    const params = infiniteParams({ startRow: 20, endRow: 40 });
    toInfiniteDatasource(
      { getRows: (p) => p.fail() },
      { onLoadStart, onFail },
    ).getRows(params);
    expect(onLoadStart).toHaveBeenCalledWith(params.api, 20, 40);
    expect(params.failCallback).toHaveBeenCalledTimes(1);
    expect(onFail).toHaveBeenCalledWith(params.api, 20, 40, 7);
    expect(params.successCallback).not.toHaveBeenCalled();
  });

  it("runs the hooks around a load and is never wrapped twice", () => {
    const beforeLoad = vi.fn();
    const afterLoad = vi.fn();
    const params = infiniteParams();
    const adapted = toInfiniteDatasource(
      { getRows: (p) => p.success({ rowData: [], rowCount: 0 }) },
      { beforeLoad, afterLoad },
    );
    adapted.getRows(params);
    expect(beforeLoad).toHaveBeenCalledWith(params.api);
    expect(afterLoad).toHaveBeenCalledWith(params.api);
    expect(toInfiniteDatasource(adapted)).toBe(adapted);
  });
});

describe("toCommunityGridOptions", () => {
  it("runs a server-side grid on the infinite row model", () => {
    const serverSideDatasource = { getRows: vi.fn() };
    const out = toCommunityGridOptions(
      {
        rowModelType: "serverSide",
        serverSideDatasource,
        serverSideInitialRowCount: 20,
        suppressServerSideFullWidthLoadingRow: true,
        isApplyServerSideTransaction: () => true,
        cacheBlockSize: 50,
        maxBlocksInCache: 10,
        rowSelection: { mode: "multiRow" },
        getRowId: identity,
      },
      translateOptions,
    );
    expect(out).toEqual({
      rowModelType: "infinite",
      datasource: { adapted: serverSideDatasource },
      infiniteInitialRowCount: 20,
      cacheBlockSize: 50,
      maxBlocksInCache: 10,
      rowSelection: { mode: "multiRow", headerCheckbox: false },
      getRowId: identity,
    });
  });

  it("drops every Enterprise-only grid option", () => {
    const out = toCommunityGridOptions(
      {
        statusBar: { statusPanels: [] },
        masterDetail: true,
        detailCellRenderer: identity,
        detailRowAutoHeight: true,
        isRowMaster: identity,
        getMainMenuItems: identity,
        getContextMenuItems: identity,
        cellSelection: true,
        enableRangeSelection: true,
        sideBar: true,
        rowGroupPanelShow: "always",
        pagination: true,
      },
      translateOptions,
    );
    expect(out).toEqual({ pagination: true });
  });

  it("translates the column options", () => {
    const out = toCommunityGridOptions(
      {
        columnDefs: [{ field: "a" }],
        defaultColDef: { flex: 1 },
        selectionColumnDef: { width: 40 },
      },
      translateOptions,
    );
    expect(out.columnDefs).toEqual([{ field: "a", translated: true }]);
    expect(out.defaultColDef).toEqual({ flex: 1, translated: true });
    expect(out.selectionColumnDef).toEqual({ width: 40, translated: true });
  });
});

describe("toCommunityColDef", () => {
  it("drops Enterprise column options and records the column menu", () => {
    const menus = new WeakMap();
    const mainMenuItems = vi.fn();
    const colDef = {
      field: "name",
      mainMenuItems,
      enableRowGroup: true,
      cellEditor: "agRichSelectCellEditor",
      cellEditorParams: { values: ["true", "false"] },
    };
    const out = toCommunityColDef(colDef, { menus });
    expect(out).toEqual({
      field: "name",
      cellEditor: "agSelectCellEditor",
      cellEditorParams: { values: ["true", "false"] },
    });
    expect(menus.get(out)).toBe(mainMenuItems);
    const menusByColId = new Map();
    toCommunityColDef({ field: "region", mainMenuItems }, { menusByColId });
    expect(menusByColId.get("region")).toBe(mainMenuItems);
    expect(toCommunityColDef(out, { menus })).toBe(out);
  });

  it("translates children and keeps translated objects stable", () => {
    const cache = new WeakMap();
    const child = { field: "b", mainMenuItems: [] };
    const group = { headerName: "G", children: [child] };
    const first = toCommunityColDef(group, { cache });
    expect(first.children).toEqual([{ field: "b" }]);
    expect(toCommunityColDef(group, { cache })).toBe(first);
  });

  it("swaps agGroupCellRenderer for the master/detail cell", () => {
    const groupCell = () => null;
    const out = toCommunityColDef(
      { field: "name", cellRenderer: "agGroupCellRenderer" },
      { groupCell },
    );
    expect(out.cellRenderer).toBe(groupCell);
    const without = toCommunityColDef(
      { field: "name", cellRenderer: "agGroupCellRenderer" },
      {},
    );
    expect(without.cellRenderer).toBeUndefined();
  });

  it("wraps a custom header component", () => {
    const Header = () => null;
    const Wrapped = () => null;
    const wrapHeader = vi.fn(() => Wrapped);
    const out = toCommunityColDef(
      { field: "a", headerComponent: Header },
      { wrapHeader },
    );
    expect(wrapHeader).toHaveBeenCalledWith(Header);
    expect(out.headerComponent).toBe(Wrapped);
  });

  it("keeps unloaded infinite rows away from the column's renderer", () => {
    const Renderer = () => null;
    const selector = vi.fn(() => ({ component: "custom" }));
    const out = toCommunityColDef(
      {
        field: "a",
        autoHeight: true,
        cellRenderer: Renderer,
        cellRendererSelector: selector,
      },
      { infinite: true, loadingCell: "agSkeletonCellRenderer" },
    );
    expect(out.autoHeight).toBeUndefined();
    expect(out.cellRenderer).toBe(Renderer);
    expect(out.cellRendererSelector({ node: { data: undefined } })).toEqual({
      component: "agSkeletonCellRenderer",
    });
    expect(selector).not.toHaveBeenCalled();
    expect(
      out.cellRendererSelector({ node: { data: { a: 1 } }, data: { a: 1 } }),
    ).toEqual({ component: "custom" });
  });

  it("leaves a column without a renderer alone on the infinite model", () => {
    const out = toCommunityColDef({ field: "a" }, { infinite: true });
    expect(out.cellRendererSelector).toBeUndefined();
  });

  it("renders failedCell on failed rows and skips selection cols", () => {
    const FailedCell = () => null;
    const state = createGridState({ serverSide: true });
    state.markFailedRange(0, 20);
    const opts = {
      infinite: true,
      loadingCell: "agSkeletonCellRenderer",
      failedCell: FailedCell,
      isFailedRow: state.isFailedRow,
      applyFailedToPlainCells: true,
    };

    const plain = toCommunityColDef({ field: "name" }, opts);
    expect(
      plain.cellRendererSelector({ node: { rowIndex: 0, data: undefined } }),
    ).toEqual({ component: FailedCell });
    expect(
      plain.cellRendererSelector({ node: { rowIndex: 25, data: undefined } }),
    ).toEqual({ component: "agSkeletonCellRenderer" });
    expect(
      plain.cellRendererSelector({
        node: { rowIndex: 0, data: { name: "x" } },
      }),
    ).toBeUndefined();

    const sel = toCommunityColDef({ colId: "ag-Grid-SelectionColumn" }, opts);
    expect(sel.cellRendererSelector).toBeUndefined();
  });
});

describe("isUnloadedRow", () => {
  it("is true only for a row without data", () => {
    expect(isUnloadedRow({ node: { data: undefined } })).toBe(true);
    expect(isUnloadedRow({ node: { data: {} } })).toBe(false);
    expect(
      isUnloadedRow({ node: { data: undefined, rowPinned: "bottom" } }),
    ).toBe(false);
    expect(isUnloadedRow({})).toBe(false);
  });
});

// A grid API stand-in with the infinite model calls the shims use.
function fakeApi(rows, { getRowId = ({ data }) => String(data.id) } = {}) {
  const listeners = {};
  const nodes = rows.map((data) => {
    const node = {
      id: data === undefined ? undefined : String(data.id),
      data,
      selected: false,
      isSelected() {
        return this.selected;
      },
      updateData: vi.fn(function updateData(next) {
        this.data = next;
      }),
    };
    return node;
  });
  const options = { getRowId, context: { c: 1 } };
  const api = {
    nodes,
    options,
    isDestroyed: () => false,
    forEachNode: (fn) => nodes.forEach(fn),
    getRowNode: (id) => nodes.find((n) => n.id === id),
    getSelectedNodes: () => nodes.filter((n) => n.selected),
    setNodesSelected: ({ nodes: picked, newValue }) => {
      for (const node of picked) {
        if (node.selected === newValue) continue;
        node.selected = newValue;
        (listeners.rowSelected ?? []).forEach((fn) => fn({ node }));
      }
    },
    addEventListener: (type, fn) => {
      (listeners[type] ??= []).push(fn);
    },
    getGridOption: (key) => options[key],
    setGridOption: vi.fn((key, value) => {
      options[key] = value;
    }),
    updateGridOptions: vi.fn((next) => Object.assign(options, next)),
    refreshInfiniteCache: vi.fn(),
    purgeInfiniteCache: vi.fn(),
    dispatchEvent: vi.fn(),
    // A user click on a row's checkbox.
    click(id, value) {
      api.setNodesSelected({
        nodes: [nodes.find((n) => n.id === id)],
        newValue: value,
      });
    },
  };
  return api;
}

describe("installServerSideApi", () => {
  const install = (api) => {
    const state = createGridState({ serverSide: true });
    state.toDatasource = (ds) => ({ adapted: ds });
    state.toColumnDefs = (defs) => defs.map((d) => ({ ...d, t: 1 }));
    installServerSideApi(api, state);
    return state;
  };

  it("refreshes and purges through the infinite cache", () => {
    const api = fakeApi([]);
    install(api);
    api.refreshServerSide();
    expect(api.refreshInfiniteCache).toHaveBeenCalledTimes(1);
    api.refreshServerSide({ purge: true });
    expect(api.purgeInfiniteCache).toHaveBeenCalledTimes(1);
    api.retryServerSideLoads();
    expect(api.refreshInfiniteCache).toHaveBeenCalledTimes(2);
  });

  it("purges failed infinite blocks on retry and clears failed ranges", () => {
    const api = fakeApi([]);
    const state = install(api);
    state.markFailedRange(0, 20);
    expect(state.isFailedRow({ rowIndex: 5, data: undefined })).toBe(true);

    api.retryServerSideLoads();
    expect(api.purgeInfiniteCache).toHaveBeenCalledTimes(1);
    expect(state.isFailedRow({ rowIndex: 5, data: undefined })).toBe(false);
  });

  it("has no row before the first one and never asks the grid for it", () => {
    const api = fakeApi([{ id: 1 }]);
    const displayed = vi.fn((index) => api.nodes[index]);
    api.getDisplayedRowAtIndex = displayed;
    install(api);
    expect(api.getDisplayedRowAtIndex(-1)).toBeUndefined();
    expect(displayed).not.toHaveBeenCalled();
    expect(api.getDisplayedRowAtIndex(0)).toBe(api.nodes[0]);
    expect(api.getDisplayedRowAtIndex(1)).toBeUndefined();
  });

  it("applies update transactions to the loaded rows by row id", () => {
    const api = fakeApi([{ id: 1, status: "running" }, { id: 2 }]);
    install(api);
    const result = api.applyServerSideTransaction({
      update: [{ id: 1, status: "paused" }, { id: 9 }],
    });
    expect(api.nodes[0].updateData).toHaveBeenCalledWith({
      id: 1,
      status: "paused",
    });
    expect(result.status).toBe("Applied");
    expect(result.update).toEqual([api.nodes[0]]);
    expect(api.refreshInfiniteCache).not.toHaveBeenCalled();
  });

  it("reloads for add or remove transactions", () => {
    const api = fakeApi([{ id: 1 }]);
    install(api);
    api.applyServerSideTransaction({ remove: [{ id: 1 }] });
    expect(api.refreshInfiniteCache).toHaveBeenCalledTimes(1);
  });

  it("sets a server-side datasource as the infinite datasource", () => {
    const api = fakeApi([]);
    const state = install(api);
    const ds = { getRows: vi.fn() };
    api.setGridOption("serverSideDatasource", ds);
    expect(api.options.datasource).toEqual({ adapted: ds });
    expect(api.getGridOption("serverSideDatasource")).toBe(ds);
    expect(state.serverSideDatasource).toBe(ds);
    api.setGridOption("statusBar", {});
    expect("statusBar" in api.options).toBe(false);
    api.updateGridOptions({ columnDefs: [{ field: "a" }], rowHeight: 30 });
    expect(api.options.columnDefs).toEqual([{ field: "a", t: 1 }]);
    expect(api.options.rowHeight).toBe(30);
  });

  it("tracks select-all and the rows toggled against it", () => {
    const api = fakeApi([{ id: 1 }, { id: 2 }, { id: 3 }, undefined]);
    install(api);
    expect(api.getServerSideSelectionState()).toEqual({
      selectAll: false,
      toggledNodes: [],
    });

    api.setServerSideSelectionState({ selectAll: true, toggledNodes: [] });
    expect(api.nodes.slice(0, 3).map((n) => n.selected)).toEqual([
      true,
      true,
      true,
    ]);

    api.click("2", false);
    expect(api.getServerSideSelectionState()).toEqual({
      selectAll: true,
      toggledNodes: ["2"],
    });

    api.deselectAll();
    expect(api.nodes.map((n) => n.selected)).toEqual([
      false,
      false,
      false,
      false,
    ]);
    expect(api.getServerSideSelectionState()).toEqual({
      selectAll: false,
      toggledNodes: [],
    });

    api.click("3", true);
    expect(api.getServerSideSelectionState()).toEqual({
      selectAll: false,
      toggledNodes: ["3"],
    });
  });

  it("selects rows that load after select-all", () => {
    const api = fakeApi([{ id: 1 }]);
    const state = install(api);
    api.setServerSideSelectionState({ selectAll: true, toggledNodes: ["5"] });
    // A new block arrives: rows 4 and 5.
    for (const id of [4, 5]) {
      api.nodes.push({
        id: String(id),
        data: { id },
        selected: false,
        isSelected() {
          return this.selected;
        },
      });
    }
    state.syncLoadedRows();
    expect(api.nodes.map((n) => [n.id, n.selected])).toEqual([
      ["1", true],
      ["4", true],
      ["5", false],
    ]);
    expect(api.getServerSideSelectionState()).toEqual({
      selectAll: true,
      toggledNodes: ["5"],
    });
  });

  it("reports a selection change no loaded row shows", () => {
    const api = fakeApi([undefined]);
    install(api);
    api.setServerSideSelectionState({ selectAll: true, toggledNodes: [] });
    expect(api.dispatchEvent).toHaveBeenCalledWith(
      expect.objectContaining({ type: "selectionChanged", api }),
    );
  });

  it("installs once per grid API", () => {
    const api = fakeApi([]);
    install(api);
    const refresh = api.refreshServerSide;
    install(api);
    expect(api.refreshServerSide).toBe(refresh);
  });
});
