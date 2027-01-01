// AG Grid Community stand-ins for the Enterprise features the app's grids use.
//
// Without an AG Grid licence key only AG Grid Community is registered (see
// src/utils/ag-grid-setup.js). An Enterprise-only grid option, column option
// or API call then logs AG Grid error #200, and a grid asking for the
// server-side row model is not built at all. These helpers translate a grid
// written for Enterprise before AG Grid sees it:
//
// - rowModelType "serverSide" runs on the Community infinite row model. The
//   server-side datasource is wrapped (request/success/fail), and the grid API
//   gets the server-side calls the app makes (refreshServerSide,
//   retryServerSideLoads, applyServerSideTransaction with `update`,
//   get/setServerSideSelectionState).
// - Enterprise-only options are removed. AgGridReact.jsx renders the status
//   bar panels under the grid, opens column menus itself and shows master
//   rows' detail under the grid.
// - agRichSelectCellEditor becomes agSelectCellEditor.

// Grid options backed by an Enterprise module (GRID_OPTIONS_MODULES in
// ag-grid-community 35).
export const ENTERPRISE_GRID_OPTIONS = [
  "allowContextMenuWithControlKey",
  "cellSelection",
  "enableAdvancedFilter",
  "enableCharts",
  "enableFillHandle",
  "enableRangeHandle",
  "enableRangeSelection",
  "findSearchValue",
  "getContextMenuItems",
  "getMainMenuItems",
  "grandTotalRow",
  "groupTotalRow",
  "masterDetail",
  "pivotMode",
  "pivotPanelShow",
  "refreshAfterGroupEdit",
  "rowGroupPanelShow",
  "rowNumbers",
  "sideBar",
  "statusBar",
  "treeData",
  "viewportDatasource",
];

// Master/detail settings; the wrapper shows the detail under the grid.
export const DETAIL_GRID_OPTIONS = [
  "detailCellRenderer",
  "detailCellRendererParams",
  "detailRowAutoHeight",
  "detailRowHeight",
  "embedFullWidthRows",
  "isRowMaster",
  "keepDetailRows",
  "keepDetailRowsCount",
];

// Column options backed by an Enterprise module (COLUMN_DEFINITION_MOD_
// VALIDATIONS in ag-grid-community 35).
export const ENTERPRISE_COLUMN_OPTIONS = [
  "aggFunc",
  "allowedAggFuncs",
  "columnChooserParams",
  "contextMenuItems",
  "defaultAggFunc",
  "enablePivot",
  "enableRowGroup",
  "enableValue",
  "groupHierarchy",
  "mainMenuItems",
  "pivot",
  "pivotIndex",
  "rowGroup",
  "rowGroupIndex",
];

// Enterprise cell editors and filters and their Community counterparts.
const COMMUNITY_CELL_EDITORS = {
  agRichSelect: "agSelectCellEditor",
  agRichSelectCellEditor: "agSelectCellEditor",
};
const COMMUNITY_FILTERS = {
  agMultiColumnFilter: "agTextColumnFilter",
  agSetColumnFilter: "agTextColumnFilter",
};

const SERVER_SIDE_OPTION = /serverSide|ServerSide/;

// Default items a Community column menu offers. They mirror the Enterprise
// defaults the app's mainMenuItems callbacks map to their own items.
export const COMMUNITY_DEFAULT_MENU_ITEMS = [
  "pinSubMenu",
  "separator",
  "autoSizeThis",
  "autoSizeAll",
  "separator",
  "resetColumns",
  "separator",
  "sortAscending",
  "sortDescending",
  "sortUnSort",
];

// Objects this module produced. AG Grid hands them back through the API
// (getGridOption, getColumnDefs copies aside), and translating one twice
// would wrap its datasource or renderers again.
const translatedColDefs = new WeakSet();
const infiniteDatasources = new WeakSet();

const omit = (source, keys) => {
  const out = { ...source };
  for (const key of keys) delete out[key];
  return out;
};

// True for a row the infinite row model created but has not loaded yet.
// The server-side row model shows such rows as loading stubs and never
// hands them to the column's cell renderer.
export const isUnloadedRow = (params) => {
  const node = params?.node;
  return Boolean(node) && node.data === undefined && !node.rowPinned;
};

const isComponent = (value) =>
  typeof value === "function" ||
  (typeof value === "object" && value !== null && "$$typeof" in value);

/**
 * Translate one column definition (and its children) for a Community grid.
 *
 * @param {object} colDef
 * @param {object} options
 * @param {boolean} options.infinite  the grid runs on the infinite row model
 * @param {Function} [options.loadingCell]  renderer for unloaded rows
 * @param {Function} [options.wrapHeader]  wraps a custom header component
 * @param {Function} [options.groupCell]  replaces agGroupCellRenderer
 * @param {WeakMap} [options.menus]  records each column's mainMenuItems
 * @param {Map} [options.menusByColId]  the same, by column id
 * @param {WeakMap} [options.cache]  keeps translated objects stable
 */
export function toCommunityColDef(colDef, options = {}) {
  if (!colDef || typeof colDef !== "object") return colDef;
  if (translatedColDefs.has(colDef)) return colDef;
  const { cache } = options;
  const cached = cache?.get(colDef);
  if (cached) return cached;

  const next = omit(colDef, ENTERPRISE_COLUMN_OPTIONS);

  if (Array.isArray(colDef.children)) {
    next.children = colDef.children.map((child) =>
      toCommunityColDef(child, options),
    );
  }

  if (typeof colDef.cellEditor === "string") {
    next.cellEditor =
      COMMUNITY_CELL_EDITORS[colDef.cellEditor] ?? colDef.cellEditor;
  }
  if (typeof colDef.filter === "string" && COMMUNITY_FILTERS[colDef.filter]) {
    next.filter = COMMUNITY_FILTERS[colDef.filter];
  }

  if (
    colDef.cellRenderer === "agGroupCellRenderer" ||
    colDef.cellRenderer === "agGroupRowRenderer"
  ) {
    if (options.groupCell) {
      next.cellRenderer = options.groupCell;
      next.cellRendererParams = {
        ...(colDef.cellRendererParams ?? {}),
        compatInnerRenderer: colDef.cellRendererParams?.innerRenderer,
      };
    } else {
      delete next.cellRenderer;
    }
  }

  if (options.infinite) {
    // autoHeight is client-side and server-side only (AG Grid warns on the
    // infinite model); rows keep the grid's row height.
    delete next.autoHeight;
    const isLeafColumn = !Array.isArray(colDef.children);
    const isSelectionColumn =
      Boolean(next.checkboxSelection) ||
      String(next.colId ?? "").startsWith("ag-Grid-SelectionColumn");
    const attachSelector =
      next.cellRenderer != null ||
      next.cellRendererSelector != null ||
      (isLeafColumn &&
        !isSelectionColumn &&
        Boolean(options.failedCell) &&
        Boolean(options.applyFailedToPlainCells));
    if (attachSelector) {
      const selector = next.cellRendererSelector;
      const loadingCell = options.loadingCell;
      const failedCell = options.failedCell;
      const isFailedRow = options.isFailedRow;
      next.cellRendererSelector = (params) => {
        if (isUnloadedRow(params)) {
          if (failedCell && isFailedRow?.(params.node)) {
            return { component: failedCell };
          }
          return loadingCell ? { component: loadingCell } : undefined;
        }
        return selector ? selector(params) : undefined;
      };
    }
  }

  if (options.wrapHeader && isComponent(colDef.headerComponent)) {
    next.headerComponent = options.wrapHeader(colDef.headerComponent);
  }

  if (colDef.mainMenuItems !== undefined) {
    options.menus?.set(next, colDef.mainMenuItems);
    // Column definitions read back from the grid (getColumnDefs) and set
    // again are copies without mainMenuItems; find their menu by column id.
    const colId = colDef.colId ?? colDef.field;
    if (colId != null)
      options.menusByColId?.set(String(colId), colDef.mainMenuItems);
  }

  translatedColDefs.add(next);
  cache?.set(colDef, next);
  return next;
}

export function toCommunityColumnDefs(columnDefs, options) {
  if (!Array.isArray(columnDefs)) return columnDefs;
  return columnDefs.map((colDef) => toCommunityColDef(colDef, options));
}

/**
 * Wrap a server-side datasource so the infinite row model can call it.
 *
 * The server-side model calls getRows({request, success, fail, api,
 * context}); the infinite model calls getRows({startRow, endRow, sortModel,
 * filterModel, successCallback, failCallback, api, context}).
 *
 * @param {object} serverSideDatasource
 * @param {object} [hooks]
 * @param {Function} [hooks.beforeLoad]  called with the grid API first
 * @param {Function} [hooks.afterLoad]  called with the grid API after rows load
 * @param {Function} [hooks.onLoadStart]  called with (api, startRow, endRow)
 * @param {Function} [hooks.onLoadSuccess]  called with (api, startRow, endRow)
 * @param {Function} [hooks.onFail]  called with (api, startRow, endRow) on fail
 */
export function toInfiniteDatasource(serverSideDatasource, hooks = {}) {
  if (
    !serverSideDatasource ||
    typeof serverSideDatasource !== "object" ||
    infiniteDatasources.has(serverSideDatasource)
  ) {
    return serverSideDatasource;
  }
  const datasource = {
    getRows(params) {
      const {
        startRow,
        endRow,
        sortModel,
        filterModel,
        successCallback,
        failCallback,
        api,
        context,
      } = params;
      // Asking the infinite model for row -1 (the row before the first) makes
      // it create a block before row 0. No server has that page: answer it
      // empty, with no last row, and never send the request.
      if (startRow < 0) {
        successCallback([], undefined);
        return;
      }
      hooks.beforeLoad?.(api);
      const loadToken = hooks.onLoadStart?.(api, startRow, endRow);
      serverSideDatasource.getRows({
        api,
        context,
        request: {
          startRow,
          endRow,
          sortModel: sortModel ?? [],
          filterModel: filterModel ?? {},
          rowGroupCols: [],
          valueCols: [],
          pivotCols: [],
          pivotMode: false,
          groupKeys: [],
        },
        success: ({ rowData, rowCount } = {}) => {
          hooks.onLoadSuccess?.(api, startRow, endRow, loadToken);
          const rows = Array.isArray(rowData) ? rowData : [];
          // The server-side model knows the end once a block comes back
          // short; the infinite model needs it as lastRow.
          let lastRow;
          if (typeof rowCount === "number" && rowCount >= 0) {
            lastRow = rowCount;
          } else if (rows.length < endRow - startRow) {
            lastRow = startRow + rows.length;
          }
          successCallback(rows, lastRow);
          hooks.afterLoad?.(api);
        },
        fail: () => {
          failCallback();
          hooks.onFail?.(api, startRow, endRow, loadToken);
        },
      });
    },
  };
  if (typeof serverSideDatasource.destroy === "function") {
    datasource.destroy = () => serverSideDatasource.destroy();
  }
  infiniteDatasources.add(datasource);
  return datasource;
}

/**
 * Translate a grid's options (React props or a gridOptions object).
 *
 * @param {object} gridProps
 * @param {object} options
 * @param {Function} options.datasource  maps a server-side datasource
 * @param {Function} options.columns  maps columnDefs
 * @param {Function} options.column  maps one column definition
 */
export function toCommunityGridOptions(gridProps, options) {
  if (!gridProps) return gridProps;
  const serverSide = gridProps.rowModelType === "serverSide";
  let next = omit(gridProps, [
    ...ENTERPRISE_GRID_OPTIONS,
    ...DETAIL_GRID_OPTIONS,
  ]);

  if (serverSide) {
    next = Object.fromEntries(
      Object.entries(next).filter(([key]) => !SERVER_SIDE_OPTION.test(key)),
    );
    next.rowModelType = "infinite";
    if (gridProps.serverSideDatasource !== undefined) {
      next.datasource = options.datasource(gridProps.serverSideDatasource);
    }
    if (
      gridProps.serverSideInitialRowCount !== undefined &&
      gridProps.infiniteInitialRowCount === undefined
    ) {
      next.infiniteInitialRowCount = gridProps.serverSideInitialRowCount;
    }
    // The infinite model has no select-all; the header checkbox would only
    // log a warning. Grids select all through setServerSideSelectionState.
    if (
      gridProps.rowSelection &&
      typeof gridProps.rowSelection === "object" &&
      gridProps.rowSelection.mode === "multiRow"
    ) {
      next.rowSelection = { ...gridProps.rowSelection, headerCheckbox: false };
    }
  }

  if (gridProps.columnDefs !== undefined) {
    next.columnDefs = options.columns(gridProps.columnDefs);
  }
  for (const key of [
    "defaultColDef",
    "autoGroupColumnDef",
    "selectionColumnDef",
  ]) {
    if (gridProps[key] !== undefined)
      next[key] = options.column(gridProps[key]);
  }
  return next;
}

const COMMUNITY_API = Symbol.for("futureagi.agGrid.communityApi");
const SERVER_SIDE_API = Symbol.for("futureagi.agGrid.serverSideApi");

const COLUMN_OPTION_KEYS = [
  "defaultColDef",
  "autoGroupColumnDef",
  "selectionColumnDef",
];

/**
 * Make the grid API take options the way the app's grids pass them: column
 * definitions set through setGridOption/updateGridOptions are translated
 * like the columnDefs prop, Enterprise-only options are dropped, and on a
 * grid converted from the server-side model a serverSideDatasource becomes
 * the infinite model's datasource. Installed once per grid API.
 */
export function installCommunityApi(api, state) {
  if (!api || api[COMMUNITY_API]) return api;
  Object.defineProperty(api, COMMUNITY_API, { value: true });

  const setGridOption = api.setGridOption.bind(api);
  const updateGridOptions = api.updateGridOptions.bind(api);
  const getGridOption = api.getGridOption.bind(api);

  const translateOptions = (options) => {
    const next = {};
    for (const [key, value] of Object.entries(options ?? {})) {
      if (key === "serverSideDatasource") {
        if (!state.serverSide) continue;
        state.serverSideDatasource = value;
        state.clearFailedRanges?.();
        next.datasource = state.toDatasource(value);
      } else if (key === "columnDefs") {
        next.columnDefs = state.toColumnDefs(value);
      } else if (COLUMN_OPTION_KEYS.includes(key)) {
        next[key] = state.toColDef(value);
      } else if (
        (state.serverSide && SERVER_SIDE_OPTION.test(key)) ||
        ENTERPRISE_GRID_OPTIONS.includes(key) ||
        DETAIL_GRID_OPTIONS.includes(key)
      ) {
        continue;
      } else {
        next[key] = value;
      }
    }
    return next;
  };

  Object.assign(api, {
    setGridOption(key, value) {
      const next = translateOptions({ [key]: value });
      for (const [k, v] of Object.entries(next)) setGridOption(k, v);
    },
    updateGridOptions(options) {
      updateGridOptions(translateOptions(options));
    },
    getGridOption(key) {
      if (key === "serverSideDatasource" && state.serverSide) {
        return state.serverSideDatasource;
      }
      return getGridOption(key);
    },
  });
  return api;
}

/**
 * Give a grid that runs on the infinite row model the server-side API calls
 * the app makes. Installed once per grid API; `state` is the grid's own
 * selection and datasource state.
 *
 * Selection follows the server-side model's shape: `selectAll` plus the ids
 * toggled against it. Loaded rows are kept in step with it, so a bulk action
 * reads the same {selectAll, toggledNodes} it did on the server-side model.
 */
export function installServerSideApi(api, state) {
  if (!api || api[SERVER_SIDE_API]) return api;
  Object.defineProperty(api, SERVER_SIDE_API, { value: true });
  installCommunityApi(api, state);

  const isLoaded = (node) => Boolean(node?.id) && node.data !== undefined;
  const wanted = (node) => state.selectAll !== state.toggled.has(node.id);

  // Brings the loaded rows in line with the selection state; true when it
  // changed any row (AG Grid then fires selectionChanged itself).
  const syncLoadedRows = () => {
    if (api.isDestroyed?.()) return false;
    const select = [];
    const deselect = [];
    if (!state.selectAll && state.toggled.size === 0) {
      deselect.push(...api.getSelectedNodes());
    } else {
      api.forEachNode((node) => {
        if (!isLoaded(node)) return;
        const want = wanted(node);
        if (node.isSelected() === want) return;
        (want ? select : deselect).push(node);
      });
    }
    if (select.length) {
      api.setNodesSelected({ nodes: select, newValue: true, source: "api" });
    }
    if (deselect.length) {
      api.setNodesSelected({ nodes: deselect, newValue: false, source: "api" });
    }
    return select.length + deselect.length > 0;
  };
  state.syncLoadedRows = syncLoadedRows;

  const record = (node) => {
    if (!isLoaded(node)) return;
    if (node.isSelected() === state.selectAll) state.toggled.delete(node.id);
    else state.toggled.add(node.id);
  };
  // AG Grid delivers API listeners after a timeout, so a read also picks up
  // a click whose event has not arrived yet.
  api.addEventListener("rowSelected", (event) => record(event?.node));
  const readSelection = () => {
    if (!api.isDestroyed?.()) api.forEachNode(record);
    return {
      selectAll: state.selectAll,
      toggledNodes: Array.from(state.toggled),
    };
  };
  // Without getRowId the infinite model clears the selection when the rows
  // are reset (sort or filter change); start over like the grid does.
  api.addEventListener("selectionChanged", (event) => {
    if (event?.source !== "rowDataChanged") return;
    state.selectAll = false;
    state.toggled = new Set();
  });

  const setSelection = ({ selectAll = false, toggledNodes = [] } = {}) => {
    state.selectAll = Boolean(selectAll);
    state.toggled = new Set(
      (Array.isArray(toggledNodes) ? toggledNodes : []).map(String),
    );
    // The server-side model reports every selection change, also one no
    // loaded row shows (select-all before the rows arrive).
    if (!syncLoadedRows() && !api.isDestroyed?.()) {
      api.dispatchEvent({
        type: "selectionChanged",
        source: "api",
        selectedNodes: api.getSelectedNodes(),
        serverSideState: null,
        api,
        context: api.getGridOption("context"),
      });
    }
  };

  const applyTransaction = (transaction = {}) => {
    const { add, remove, update } = transaction;
    if (add?.length || remove?.length) {
      api.refreshInfiniteCache();
      return { status: "Applied", add: [], remove: [], update: [] };
    }
    const getRowId = api.getGridOption("getRowId");
    const updated = [];
    if (typeof getRowId === "function") {
      for (const data of update ?? []) {
        const id = getRowId({
          data,
          level: 0,
          parentKeys: [],
          api,
          context: api.getGridOption("context"),
        });
        const node = id == null ? undefined : api.getRowNode(String(id));
        if (!node) continue;
        if (typeof node.updateData === "function") node.updateData(data);
        else node.setData(data);
        updated.push(node);
      }
    }
    return { status: "Applied", add: [], remove: [], update: updated };
  };

  // The infinite row model lays every row out at the grid's rowHeight and
  // has no onRowHeightChanged, expandAll or collapseAll (AG Grid logs an
  // error and does nothing). The grids change row height by setting it on
  // every row and then calling onRowHeightChanged; that height becomes the
  // grid's rowHeight, which the infinite model applies to every row.
  const applyRowHeight = () => {
    if (api.isDestroyed?.()) return;
    let height;
    api.forEachNode((node) => {
      if (height === undefined && isLoaded(node) && node.rowHeight > 0) {
        height = node.rowHeight;
      }
    });
    if (height !== undefined && height !== api.getGridOption("rowHeight")) {
      api.setGridOption("rowHeight", height);
    }
  };

  const displayedRowAt = api.getDisplayedRowAtIndex?.bind(api);

  Object.assign(api, {
    // No row, like the server-side model. The infinite model has no lower
    // limit: for index -1 it makes a row and loads the page before the first.
    getDisplayedRowAtIndex: (index) =>
      index < 0 ? undefined : displayedRowAt?.(index),
    setServerSideDatasource(datasource) {
      api.setGridOption("serverSideDatasource", datasource);
    },
    // refreshServerSide() keeps the rows on screen while it reloads, like
    // refreshInfiniteCache(); {purge: true} empties the cache first. Failed
    // blocks in the infinite cache must be purged so AG Grid re-requests them.
    refreshServerSide(params) {
      const hadFailed = (state.failedRanges?.length ?? 0) > 0;
      state.clearFailedRanges?.();
      if (params?.purge || hadFailed) api.purgeInfiniteCache();
      else api.refreshInfiniteCache();
    },
    retryServerSideLoads: () => {
      const hadFailed = (state.failedRanges?.length ?? 0) > 0;
      state.clearFailedRanges?.();
      if (hadFailed) api.purgeInfiniteCache();
      else api.refreshInfiniteCache();
    },
    applyServerSideTransaction: applyTransaction,
    applyServerSideTransactionAsync(transaction, callback) {
      const result = applyTransaction(transaction);
      callback?.(result);
    },
    flushServerSideAsyncTransactions: () => {},
    getServerSideSelectionState: readSelection,
    setServerSideSelectionState: setSelection,
    getServerSideGroupLevelState: () => [],
    selectAll: () => setSelection({ selectAll: true, toggledNodes: [] }),
    deselectAll: () => setSelection({ selectAll: false, toggledNodes: [] }),
    onRowHeightChanged: applyRowHeight,
    // No row groups here; a master row's detail panel is AgGridReact's.
    expandAll: () => {},
    collapseAll: () => state.collapseDetail?.(),
  });
  return api;
}

export const createGridState = ({ serverSide = false } = {}) => {
  const state = {
    serverSide,
    selectAll: false,
    toggled: new Set(),
    loadEpoch: 0,
    failedRanges: [],
    serverSideDatasource: undefined,
    syncLoadedRows: () => {},
    collapseDetail: () => {},
    toDatasource: (datasource) => datasource,
    toColumnDefs: (columnDefs) => columnDefs,
    toColDef: (colDef) => colDef,
    isFailedRow(node) {
      if (!node || node.data !== undefined) return false;
      if (node.failedLoad) return true;
      const rowIndex = node.rowIndex;
      if (typeof rowIndex !== "number") return false;
      return state.failedRanges.some(
        ([start, end]) => rowIndex >= start && rowIndex < end,
      );
    },
    markFailedRange(startRow, endRow) {
      if (typeof startRow !== "number" || typeof endRow !== "number") return;
      state.clearFailedRange(startRow, endRow);
      state.failedRanges.push([startRow, endRow]);
    },
    clearFailedRange(startRow, endRow) {
      if (typeof startRow !== "number" || typeof endRow !== "number") return;
      state.failedRanges = state.failedRanges.filter(
        ([start, end]) => end <= startRow || start >= endRow,
      );
    },
    clearFailedRanges() {
      state.loadEpoch += 1;
      state.failedRanges = [];
    },
  };
  return state;
};
