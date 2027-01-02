// The app's AgGridReact. Import it from here, never from "ag-grid-react".
//
// With an AG Grid licence key (Enterprise) it is AG Grid's own component,
// unchanged. Without one only AG Grid Community is registered, and this
// component runs the grid on Community stand-ins for the Enterprise features
// (see communityCompat.js), so a keyless self-hosted install shows no trial
// watermark, logs no licence banner and still builds every grid:
//
// - the server-side row model runs on the infinite row model;
// - status bar panels render in a footer under the grid;
// - a column header's menu button opens the column's menu items here;
// - a master row's detail opens in a panel under the grid.
import React, {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { AgGridReact as AgGridReactBase } from "ag-grid-react";
import { Box, Divider, IconButton, Menu, MenuItem } from "@mui/material";
import Iconify from "src/components/iconify";
import "src/utils/ag-grid-setup";
import { isAgGridEnterpriseEnabled } from "src/utils/ag-grid-license";
import {
  COMMUNITY_DEFAULT_MENU_ITEMS,
  createGridState,
  installCommunityApi,
  installServerSideApi,
  toCommunityColDef,
  toCommunityColumnDefs,
  toCommunityGridOptions,
  toInfiniteDatasource,
} from "./communityCompat";

// Per grid API: opens that grid's column menu, toggles its detail panel.
const columnMenuOpeners = new WeakMap();
const detailTogglers = new WeakMap();

const wrappedHeaders = new WeakMap();

// Whether a component can hold a ref (a class, or forwardRef, possibly
// memoised), the components AG Grid itself passes a ref to.
const takesRef = (Component) => {
  if (!Component) return false;
  if (Component.prototype?.isReactComponent) return true;
  if (Component.$$typeof === Symbol.for("react.forward_ref")) return true;
  if (Component.$$typeof === Symbol.for("react.memo")) {
    return takesRef(Component.type);
  }
  return false;
};

// A custom header calls props.showColumnMenu(button). On Community that menu
// has no room for the column's own items, so open them here instead.
function withCommunityColumnMenu(Header) {
  const cached = wrappedHeaders.get(Header);
  if (cached) return cached;
  const withRef = takesRef(Header);
  function CommunityColumnMenuHeader(props, ref) {
    const { api, column, showColumnMenu } = props;
    const openMenu = useCallback(
      (anchor) => {
        const open = columnMenuOpeners.get(api);
        if (open?.(anchor, column)) return;
        showColumnMenu?.(anchor);
      },
      [api, column, showColumnMenu],
    );
    return (
      <Header
        {...(withRef ? { ref } : {})}
        {...props}
        showColumnMenu={openMenu}
      />
    );
  }
  const headerPropTypes = {
    api: PropTypes.object,
    column: PropTypes.object,
    showColumnMenu: PropTypes.func,
  };
  // React rejects propTypes on a forwardRef render function; they go on the
  // forwardRef component instead.
  if (!withRef) CommunityColumnMenuHeader.propTypes = headerPropTypes;
  const Wrapped = withRef
    ? forwardRef(CommunityColumnMenuHeader)
    : CommunityColumnMenuHeader;
  if (withRef) Wrapped.propTypes = headerPropTypes;
  Wrapped.displayName = `CommunityColumnMenu(${
    Header.displayName || Header.name || "Header"
  })`;
  wrappedHeaders.set(Header, Wrapped);
  return Wrapped;
}

// Stands in for agGroupCellRenderer on a master/detail grid: a chevron that
// opens the row's detail under the grid, then the cell's value.
function CommunityMasterCell(props) {
  const { api, node, data, valueFormatted, value } = props;
  const Inner = props.compatInnerRenderer;
  const toggler = detailTogglers.get(api);
  const isMaster = toggler?.isMaster(data) ?? false;
  const expanded = toggler?.isExpanded(node?.id) ?? false;
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
    >
      {isMaster ? (
        <IconButton
          size="small"
          aria-label={expanded ? "Hide details" : "Show details"}
          aria-expanded={expanded}
          onClick={(event) => {
            event.stopPropagation();
            toggler?.toggle(node);
          }}
          sx={{ p: 0.25 }}
        >
          <Box
            component="span"
            className={`ag-icon ag-icon-${expanded ? "tree-open" : "tree-closed"}`}
          />
        </IconButton>
      ) : null}
      {Inner ? (
        <Inner {...props} />
      ) : (
        <span>{valueFormatted ?? value ?? ""}</span>
      )}
    </Box>
  );
}

CommunityMasterCell.propTypes = {
  api: PropTypes.object,
  node: PropTypes.object,
  data: PropTypes.any,
  value: PropTypes.any,
  valueFormatted: PropTypes.any,
  compatInnerRenderer: PropTypes.any,
};

// The header checkbox of a server-side grid on the infinite row model, which
// has no select-all of its own: it selects every row, loaded or not, through
// the server-side selection state the grid's bulk actions read.
function CommunitySelectAllHeader({ api }) {
  const read = useCallback(
    () =>
      api?.getServerSideSelectionState?.() ?? {
        selectAll: false,
        toggledNodes: [],
      },
    [api],
  );
  const [selection, setSelection] = useState(read);
  useEffect(() => {
    if (!api) return undefined;
    const update = () => setSelection(read());
    api.addEventListener("selectionChanged", update);
    api.addEventListener("modelUpdated", update);
    return () => {
      if (api.isDestroyed?.()) return;
      api.removeEventListener("selectionChanged", update);
      api.removeEventListener("modelUpdated", update);
    };
  }, [api, read]);
  const toggled = selection.toggledNodes?.length ?? 0;
  const checked = Boolean(selection.selectAll) && toggled === 0;
  const indeterminate =
    !checked && (Boolean(selection.selectAll) || toggled > 0);
  const inputRef = useRef(null);
  useEffect(() => {
    if (inputRef.current) inputRef.current.indeterminate = indeterminate;
  }, [indeterminate]);
  return (
    <div
      className={`ag-wrapper ag-input-wrapper ag-checkbox-input-wrapper${
        checked ? " ag-checked" : ""
      }${indeterminate ? " ag-indeterminate" : ""}`}
    >
      <input
        ref={inputRef}
        type="checkbox"
        className="ag-input-field-input ag-checkbox-input"
        aria-label="Toggle All Rows Selection"
        checked={checked}
        onChange={() =>
          api?.setServerSideSelectionState?.({
            selectAll: !checked,
            toggledNodes: [],
          })
        }
      />
    </div>
  );
}

CommunitySelectAllHeader.propTypes = { api: PropTypes.object };

// Enterprise draws its select-all checkbox beside a header that the grid
// brings for the selection column, so a blank one still has the checkbox.
function CommunitySelectionHeader({ ownHeader: OwnHeader, ...props }) {
  return (
    <>
      <CommunitySelectAllHeader api={props.api} />
      <OwnHeader {...props} />
    </>
  );
}

CommunitySelectionHeader.propTypes = {
  api: PropTypes.object,
  ownHeader: PropTypes.elementType.isRequired,
};

const BUILT_IN_MENU_ITEMS = {
  sortAscending: (api, column) => ({
    name: "Sort Ascending",
    action: () =>
      api.applyColumnState({
        state: [{ colId: column.getColId(), sort: "asc" }],
        defaultState: { sort: null },
      }),
  }),
  sortDescending: (api, column) => ({
    name: "Sort Descending",
    action: () =>
      api.applyColumnState({
        state: [{ colId: column.getColId(), sort: "desc" }],
        defaultState: { sort: null },
      }),
  }),
  sortUnSort: (api, column) => ({
    name: "Clear Sort",
    action: () =>
      api.applyColumnState({
        state: [{ colId: column.getColId(), sort: null }],
      }),
  }),
  autoSizeThis: (api, column) => ({
    name: "Autosize This Column",
    action: () => api.autoSizeColumns([column.getColId()]),
  }),
  autoSizeAll: (api) => ({
    name: "Autosize All Columns",
    action: () => api.autoSizeAllColumns(),
  }),
  resetColumns: (api) => ({
    name: "Reset Columns",
    action: () => api.resetColumnState(),
  }),
  pinSubMenu: (api, column) => ({
    name: "Pin Column",
    subMenu: [
      { name: "No Pin", action: () => api.setColumnsPinned([column], null) },
      {
        name: "Pin Left",
        action: () => api.setColumnsPinned([column], "left"),
      },
      {
        name: "Pin Right",
        action: () => api.setColumnsPinned([column], "right"),
      },
    ],
  }),
};

// Menu entries as AG Grid's MenuItemDef: "separator", a built-in name, or
// {name, action, disabled, subMenu}. Built-ins without a Community
// equivalent (column chooser, grouping, aggregation) are left out.
function toMenuEntries(items, api, column) {
  const entries = [];
  for (const item of items ?? []) {
    if (item === "separator") {
      if (entries.length && entries[entries.length - 1] !== "separator") {
        entries.push("separator");
      }
      continue;
    }
    const def =
      typeof item === "string"
        ? BUILT_IN_MENU_ITEMS[item]?.(api, column)
        : item;
    if (!def?.name) continue;
    entries.push(def);
  }
  while (entries[entries.length - 1] === "separator") entries.pop();
  return entries;
}

function CommunityColumnMenu({ menu, onClose }) {
  const rows = [];
  const add = (entry, depth, key) => {
    if (entry === "separator") {
      rows.push(<Divider key={key} />);
      return;
    }
    if (Array.isArray(entry.subMenu)) {
      rows.push(
        <MenuItem key={key} disabled sx={{ opacity: "1 !important" }}>
          {entry.name}
        </MenuItem>,
      );
      toMenuEntries(entry.subMenu, menu.api, menu.column).forEach((sub, i) =>
        add(sub, depth + 1, `${key}.${i}`),
      );
      return;
    }
    rows.push(
      <MenuItem
        key={key}
        disabled={Boolean(entry.disabled)}
        selected={Boolean(entry.checked)}
        sx={depth ? { pl: 2 + depth * 2 } : undefined}
        onClick={() => {
          onClose();
          entry.action?.();
        }}
      >
        {entry.checked ? (
          <Iconify
            icon="solar:check-read-linear"
            width={15}
            sx={{ mr: 1, flexShrink: 0, color: "primary.main" }}
          />
        ) : null}
        {entry.name}
      </MenuItem>,
    );
  };
  (menu?.entries ?? []).forEach((entry, i) => add(entry, 0, String(i)));
  return (
    <Menu
      open={Boolean(menu)}
      anchorEl={menu?.anchor ?? null}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
    >
      {rows}
    </Menu>
  );
}

CommunityColumnMenu.propTypes = {
  menu: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};

function CommunityStatusBar({ statusBar, api }) {
  const panels = (statusBar?.statusPanels ?? []).filter(
    (panel) => panel && typeof panel.statusPanel !== "string",
  );
  if (!api || !panels.length) return null;
  const context = api.getGridOption?.("context");
  const byAlign = { left: [], center: [], right: [] };
  panels.forEach((panel, index) => {
    const Panel = panel.statusPanel;
    const align = byAlign[panel.align] ? panel.align : "right";
    byAlign[align].push(
      <Panel
        key={panel.key ?? index}
        api={api}
        context={context}
        {...(panel.statusPanelParams ?? {})}
      />,
    );
  });
  return (
    <Box
      className="ag-community-status-bar"
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 2,
        minHeight: 36,
        px: 1.5,
        borderTop: "1px solid",
        borderColor: "divider",
        flex: "0 0 auto",
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 2 }}>
        {byAlign.left}
      </Box>
      <Box sx={{ display: "flex", alignItems: "center", gap: 2 }}>
        {byAlign.center}
      </Box>
      <Box sx={{ display: "flex", alignItems: "center", gap: 2 }}>
        {byAlign.right}
      </Box>
    </Box>
  );
}

CommunityStatusBar.propTypes = {
  statusBar: PropTypes.object,
  api: PropTypes.object,
};

function CommunityLoadErrorCell({ api }) {
  const getLocaleText = api?.getGridOption?.("getLocaleText");
  const localeText = api?.getGridOption?.("localeText");
  const text =
    (typeof getLocaleText === "function"
      ? getLocaleText({
          key: "loadingError",
          defaultValue: "Unable to load rows",
        })
      : undefined) ??
    localeText?.loadingError ??
    "Unable to load rows";
  return <span className="ag-loading-error">{text}</span>;
}

CommunityLoadErrorCell.propTypes = {
  api: PropTypes.object,
};

function redrawUnloadedRange(gridApi, startRow, endRow) {
  if (!gridApi || gridApi.isDestroyed?.()) return;
  const rowCount = gridApi.getDisplayedRowCount?.() ?? 0;
  const upper = Math.min(endRow, rowCount);
  const rowNodes = [];
  for (let i = Math.max(0, startRow); i < upper; i += 1) {
    const node = gridApi.getDisplayedRowAtIndex?.(i);
    if (node && node.data === undefined) {
      rowNodes.push(node);
    }
  }
  if (rowNodes.length) {
    gridApi.redrawRows?.({ rowNodes });
  }
}

const CommunityAgGridReact = forwardRef(
  function CommunityAgGridReact(props, ref) {
    const baseRef = useRef(null);
    const latestProps = useRef(props);
    latestProps.current = props;

    // Keep the DOM the same for the grid's whole life: a footer or detail
    // panel that came and went would remount the grid.
    const [withPanels] = useState(
      () => "statusBar" in props || "masterDetail" in props,
    );
    const [api, setApi] = useState(null);
    const [menu, setMenu] = useState(null);
    const [expanded, setExpanded] = useState(null);
    const expandedRef = useRef(expanded);
    expandedRef.current = expanded;
    const [, setModelVersion] = useState(0);

    // The row model and master/detail are fixed when AG Grid creates the
    // grid, so the translation is too.
    const [isServerSide] = useState(() => props.rowModelType === "serverSide");
    const [masterDetail] = useState(() => Boolean(props.masterDetail));
    const gridState = useRef(null);
    gridState.current ??= createGridState({ serverSide: isServerSide });
    const serverSide = gridState.current;
    const caches = useRef({
      colDefs: new WeakMap(),
      plainColDefs: new WeakMap(),
      datasources: new WeakMap(),
      menus: new WeakMap(),
      menusByColId: new Map(),
    }).current;

    const columnOptions = useMemo(
      () => ({
        infinite: isServerSide,
        loadingCell: "agSkeletonCellRenderer",
        failedCell: isServerSide ? CommunityLoadErrorCell : undefined,
        isFailedRow: isServerSide ? serverSide.isFailedRow : undefined,
        wrapHeader: withCommunityColumnMenu,
        groupCell: masterDetail ? CommunityMasterCell : undefined,
        menus: caches.menus,
        menusByColId: caches.menusByColId,
        cache: caches.colDefs,
      }),
      [isServerSide, masterDetail, caches, serverSide],
    );

    const columnDefsOptions = useMemo(
      () => ({
        ...columnOptions,
        applyFailedToPlainCells: isServerSide,
        cache: caches.plainColDefs,
      }),
      [columnOptions, isServerSide, caches],
    );

    const propDatasource =
      props.serverSideDatasource ?? props.gridOptions?.serverSideDatasource;
    const prevPropDatasourceRef = useRef(propDatasource);
    if (prevPropDatasourceRef.current !== propDatasource) {
      prevPropDatasourceRef.current = propDatasource;
      if (propDatasource !== undefined) {
        serverSide.serverSideDatasource = propDatasource;
        serverSide.clearFailedRanges();
      }
    }

    const toDatasource = useCallback(
      (datasource) => {
        if (!datasource || typeof datasource !== "object") return datasource;
        serverSide.serverSideDatasource ??= datasource;
        let adapted = caches.datasources.get(datasource);
        if (!adapted) {
          const isCurrent = (loadToken) =>
            serverSide.serverSideDatasource === datasource &&
            loadToken === serverSide.loadEpoch;
          adapted = toInfiniteDatasource(datasource, {
            beforeLoad: (gridApi) => installServerSideApi(gridApi, serverSide),
            afterLoad: () => serverSide.syncLoadedRows(),
            onLoadStart: (gridApi, startRow, endRow) => {
              const loadToken = serverSide.loadEpoch;
              if (serverSide.serverSideDatasource !== datasource) {
                return loadToken;
              }
              const hadFailed = serverSide.failedRanges.length > 0;
              serverSide.clearFailedRange(startRow, endRow);
              if (hadFailed) redrawUnloadedRange(gridApi, startRow, endRow);
              return loadToken;
            },
            onLoadSuccess: (_gridApi, startRow, endRow, loadToken) => {
              if (!isCurrent(loadToken)) return;
              serverSide.clearFailedRange(startRow, endRow);
            },
            onFail: (gridApi, startRow, endRow, loadToken) => {
              if (!isCurrent(loadToken)) return;
              serverSide.markFailedRange(startRow, endRow);
              if (!gridApi || gridApi.isDestroyed?.()) return;
              gridApi.hideOverlay?.();
              redrawUnloadedRange(gridApi, startRow, endRow);
            },
          });
          caches.datasources.set(datasource, adapted);
        }
        return adapted;
      },
      [caches, serverSide],
    );
    const toColumnDefs = useCallback(
      (columnDefs) => toCommunityColumnDefs(columnDefs, columnDefsOptions),
      [columnDefsOptions],
    );
    const toColDef = useCallback(
      (colDef) => toCommunityColDef(colDef, columnOptions),
      [columnOptions],
    );
    serverSide.toDatasource = toDatasource;
    serverSide.toColumnDefs = toColumnDefs;
    serverSide.toColDef = toColDef;
    // api.collapseAll() closes an open detail panel (Settings > Members
    // collapses its rows when a filter changes).
    serverSide.collapseDetail = () => setExpanded(null);
    serverSide.serverSideDatasource ??= props.serverSideDatasource;

    const translate = useCallback(
      (gridProps) =>
        toCommunityGridOptions(gridProps, {
          datasource: toDatasource,
          columns: toColumnDefs,
          column: toColDef,
        }),
      [toDatasource, toColumnDefs, toColDef],
    );

    // Translate prop by prop so an unchanged prop keeps its identity: AG Grid
    // re-applies every prop whose reference changes.
    const {
      columnDefs,
      defaultColDef,
      autoGroupColumnDef,
      selectionColumnDef,
      serverSideDatasource,
      rowSelection,
      gridOptions,
      onGridReady,
      statusBar,
      containerStyle,
      ...rest
    } = props;
    const translatedColumnDefs = useMemo(
      () => (columnDefs === undefined ? undefined : toColumnDefs(columnDefs)),
      [columnDefs, toColumnDefs],
    );
    const translatedDefaultColDef = useMemo(
      () => (defaultColDef === undefined ? undefined : toColDef(defaultColDef)),
      [defaultColDef, toColDef],
    );
    const translatedAutoGroupColumnDef = useMemo(
      () =>
        autoGroupColumnDef === undefined
          ? undefined
          : toColDef(autoGroupColumnDef),
      [autoGroupColumnDef, toColDef],
    );
    // The infinite row model has no header checkbox; a server-side grid that
    // had one gets the select-all header instead, beside any header of its own.
    const selectAllHeader =
      isServerSide &&
      rowSelection !== null &&
      typeof rowSelection === "object" &&
      rowSelection.mode === "multiRow" &&
      rowSelection.headerCheckbox !== false;
    const translatedSelectionColumnDef = useMemo(() => {
      const translated =
        selectionColumnDef === undefined
          ? undefined
          : toColDef(selectionColumnDef);
      const ownHeader = translated?.headerComponent;
      // A registered header is known to AG Grid by its name only.
      if (!selectAllHeader || typeof ownHeader === "string") return translated;
      if (!ownHeader)
        return {
          ...(translated ?? {}),
          headerComponent: CommunitySelectAllHeader,
        };
      return {
        ...translated,
        headerComponent: CommunitySelectionHeader,
        headerComponentParams: {
          ...translated.headerComponentParams,
          ownHeader,
        },
      };
    }, [selectionColumnDef, toColDef, selectAllHeader]);
    const translatedRowSelection = useMemo(
      () =>
        translate({ rowModelType: props.rowModelType, rowSelection })
          .rowSelection,
      [translate, props.rowModelType, rowSelection],
    );
    const translatedGridOptions = useMemo(
      () => (gridOptions ? translate(gridOptions) : gridOptions),
      [gridOptions, translate],
    );
    const datasource = useMemo(
      () => (isServerSide ? toDatasource(serverSideDatasource) : undefined),
      [isServerSide, serverSideDatasource, toDatasource],
    );

    const otherProps = translate(rest);
    const gridContainerStyle = useMemo(
      () =>
        withPanels
          ? { ...(containerStyle ?? {}), flex: "1 1 auto", minHeight: 0 }
          : containerStyle,
      [withPanels, containerStyle],
    );

    const exposeApi = useCallback(
      (gridApi) => {
        if (!gridApi) return;
        if (isServerSide) installServerSideApi(gridApi, serverSide);
        else installCommunityApi(gridApi, serverSide);
        columnMenuOpeners.set(gridApi, (anchor, column) => {
          // Column groups have no column menu of their own.
          if (typeof column?.getColId !== "function") return false;
          const userColDef =
            column?.getUserProvidedColDef?.() ?? column?.getColDef?.();
          const current = latestProps.current;
          const source =
            caches.menus.get(userColDef) ??
            caches.menusByColId.get(String(column.getColId())) ??
            current.defaultColDef?.mainMenuItems ??
            current.getMainMenuItems;
          // A filterable column without items of its own keeps the Community
          // filter popup; any other gets AG Grid's default menu, as on
          // Enterprise, where a column that can't be sorted has no sort items.
          if (source === undefined && column.isFilterAllowed?.()) return false;
          const params = {
            api: gridApi,
            context: gridApi.getGridOption("context"),
            column,
            defaultItems: [...COMMUNITY_DEFAULT_MENU_ITEMS],
          };
          const items =
            typeof source === "function"
              ? source(params)
              : source ??
                params.defaultItems.filter(
                  (item) =>
                    !item.startsWith("sort") || column.isSortable?.() !== false,
                );
          const entries = toMenuEntries(items, gridApi, column);
          if (!entries.length) return false;
          setMenu({ anchor, api: gridApi, column, entries });
          return true;
        });
        detailTogglers.set(gridApi, {
          isMaster: (data) => {
            const isRowMaster = latestProps.current.isRowMaster;
            return (
              data !== undefined &&
              (typeof isRowMaster === "function" ? isRowMaster(data) : true)
            );
          },
          isExpanded: (id) => id != null && expandedRef.current?.id === id,
          toggle: (node) =>
            setExpanded((prev) =>
              prev?.id === node?.id ? null : { id: node?.id, data: node?.data },
            ),
        });
        setApi((prev) => (prev === gridApi ? prev : gridApi));
      },
      [caches, isServerSide, serverSide],
    );

    // Re-render master cells (chevron state) when the detail opens/closes.
    useEffect(() => {
      if (!masterDetail || !api || api.isDestroyed?.()) return;
      api.refreshCells({ force: true, suppressFlash: true });
    }, [api, expanded, masterDetail]);

    // The detail panel follows its row's data across refreshes.
    useEffect(() => {
      if (!api || !masterDetail) return undefined;
      const onModelUpdated = () => setModelVersion((n) => n + 1);
      api.addEventListener("modelUpdated", onModelUpdated);
      return () => {
        if (!api.isDestroyed?.()) {
          api.removeEventListener("modelUpdated", onModelUpdated);
        }
      };
    }, [api, masterDetail]);

    const handleGridReady = useCallback(
      (event) => {
        exposeApi(event?.api);
        latestProps.current.onGridReady?.(event);
      },
      [exposeApi],
    );

    const setBaseRef = useCallback(
      (instance) => {
        baseRef.current = instance;
        // The grid API reaches ref.current.api before gridReady; install
        // the server-side calls on it as soon as AG Grid hands it over.
        instance?.registerApiListener?.(exposeApi);
      },
      [exposeApi],
    );
    useImperativeHandle(ref, () => baseRef.current, [api]);

    const grid = (
      <AgGridReactBase
        ref={setBaseRef}
        {...otherProps}
        {...(gridOptions !== undefined
          ? { gridOptions: translatedGridOptions }
          : {})}
        {...(columnDefs !== undefined
          ? { columnDefs: translatedColumnDefs }
          : {})}
        {...(defaultColDef !== undefined
          ? { defaultColDef: translatedDefaultColDef }
          : {})}
        {...(autoGroupColumnDef !== undefined
          ? { autoGroupColumnDef: translatedAutoGroupColumnDef }
          : {})}
        {...(translatedSelectionColumnDef !== undefined
          ? { selectionColumnDef: translatedSelectionColumnDef }
          : {})}
        {...(rowSelection !== undefined
          ? { rowSelection: translatedRowSelection }
          : {})}
        {...(datasource !== undefined ? { datasource } : {})}
        containerStyle={gridContainerStyle}
        onGridReady={handleGridReady}
      />
    );

    const menuElement = (
      <CommunityColumnMenu menu={menu} onClose={() => setMenu(null)} />
    );

    if (!withPanels) {
      return (
        <>
          {grid}
          {menuElement}
        </>
      );
    }

    const Detail = props.detailCellRenderer;
    const detailNode =
      expanded && api && !api.isDestroyed?.()
        ? api.getRowNode(expanded.id)
        : undefined;
    const detailData = detailNode?.data ?? expanded?.data;

    return (
      <Box
        className="ag-community-grid"
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
        }}
      >
        {grid}
        {Detail && expanded && api ? (
          <Box
            className="ag-community-detail"
            sx={{
              flex: "0 1 auto",
              maxHeight: "50%",
              overflow: "auto",
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <Detail
              // One panel serves every row. A new row gets a new panel, so
              // nothing it holds (a role choice) carries over to the next.
              key={expanded.id}
              {...(props.detailCellRendererParams ?? {})}
              belowGrid
              api={api}
              node={detailNode}
              data={detailData}
              context={api.getGridOption("context")}
            />
          </Box>
        ) : null}
        <CommunityStatusBar statusBar={statusBar} api={api} />
        {menuElement}
      </Box>
    );
  },
);

CommunityAgGridReact.propTypes = {
  columnDefs: PropTypes.array,
  autoGroupColumnDef: PropTypes.object,
  selectionColumnDef: PropTypes.object,
  rowSelection: PropTypes.oneOfType([PropTypes.object, PropTypes.string]),
  gridOptions: PropTypes.object,
  statusBar: PropTypes.object,
  containerStyle: PropTypes.object,
  rowModelType: PropTypes.string,
  masterDetail: PropTypes.bool,
  detailCellRenderer: PropTypes.any,
  detailCellRendererParams: PropTypes.object,
  isRowMaster: PropTypes.func,
  serverSideDatasource: PropTypes.object,
  getMainMenuItems: PropTypes.any,
  defaultColDef: PropTypes.object,
  onGridReady: PropTypes.func,
};

// Typed for TypeScript callers: the same props as AG Grid's own AgGridReact,
// and a ref whose instance has `.api`.
/**
 * @type {import("react").ForwardRefExoticComponent<
 *   import("ag-grid-react").AgGridReactProps & import("react").RefAttributes<any>
 * >}
 */
export const AgGridReact = forwardRef(function AgGridReact(props, ref) {
  const [enterprise] = useState(isAgGridEnterpriseEnabled);
  if (enterprise) return <AgGridReactBase ref={ref} {...props} />;
  return <CommunityAgGridReact ref={ref} {...props} />;
});

export default AgGridReact;
