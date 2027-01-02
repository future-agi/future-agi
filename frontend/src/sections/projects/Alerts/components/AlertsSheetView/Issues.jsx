import SelectionBar from "src/components/selection-bar";
import {
  Badge,
  Box,
  IconButton,
  Stack,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import SvgColor from "src/components/svg-color";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import ColumnDropdown from "src/components/ColumnDropdown/ColumnDropdown";
import { ObjectFilterPanel } from "src/components/filter";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import {
  ISSUE_FILTER_FIELDS,
  issueColumns,
  normalizeAlertDetail,
} from "../../common";
import { camelCase } from "lodash";
import { useAlertStore } from "../../store/useAlertStore";
import { useAlertSheetView } from "../../store/useAlertSheetView";
import { useAlertSheetFilterShallow } from "../../store/useAlertSheetFilterStore";
import { buildFilterParams } from "../../store/alertFilterState";
import logger from "src/utils/logger";
import { APP_CONSTANTS } from "src/utils/constants";
import { VIEWER_CANT_CREATE_ALERTS } from "src/sections/projects/runPermission";

const ISSUES_BLOCK_SIZE = 10;
// One poll runs at a time, so a request that hangs must not stop the rest.
const ISSUES_POLL_TIMEOUT_MS = 30000;

// Below sm the issues panel is about 320 px wide. Shared out by flex, the Issue
// column fell to 36 px and its header read "I". On a phone every column keeps a
// width its header and its cells read in, and the grid scrolls sideways inside
// itself. From sm up the columns are left as they are.
const PHONE_COLUMN_MIN_WIDTH = {
  message: 160,
  type: 108,
  resolved: 114,
  // "dd-MM-yyyy, HH:mm" in full.
  created_at: 140,
  // The 71 px Actions button and the cell's 16 px padding on each side.
  actions: 104,
};

function suppressIssueActionKeys({ event }) {
  const button = event.target
    .closest(".ag-cell")
    ?.querySelector("button:enabled");
  if (!button) return false;

  const onButton = button.contains(event.target);
  if (event.key === "Tab") {
    // Enter the custom control from its cell, then let the grid move to
    // the adjacent cell when tabbing out of the control.
    if (onButton || event.shiftKey) return false;
    event.preventDefault();
    button.focus({ preventScroll: true });
    return true;
  }

  if (!["Enter", " ", "F2"].includes(event.key)) return false;
  // Once focused, the button handles Enter and Space natively. Don't let
  // the grid use Space to change the selected issue instead.
  if (onButton && event.key !== "F2") return true;
  event.preventDefault();
  if (event.repeat) return true;

  button.focus({ preventScroll: true });
  if (event.key === " ") {
    // Opening on keydown would send the Space keyup to the newly focused
    // menu item, which would activate it. Match native button timing.
    const press = new AbortController();
    const options = { signal: press.signal };
    button.addEventListener("blur", () => press.abort(), options);
    button.addEventListener(
      "keyup",
      (release) => {
        if (release.key !== " ") return;
        release.preventDefault();
        press.abort();
        button.click();
      },
      options,
    );
  } else {
    button.click();
  }
  return true;
}

const TableAction = () => {
  const { activeFilters, hasValidFilters, setActiveFilters } =
    useAlertSheetFilterShallow();
  const { setColumnDefs, columnDefs, setColumns, columns } =
    useAlertSheetView();
  const columnConfigureRef = useRef();
  const filterRef = useRef();
  const [openColumnConfigure, setOpenColumnConfigure] = useState(false);
  const [openFilter, setOpenFilter] = useState(false);

  const onColumnVisibilityChange = (columnId) => {
    const newColumnData = columns.map((col) =>
      col.id === columnId ? { ...col, isVisible: !col.isVisible } : col,
    );

    const updatedDefs = columnDefs.map((colDef) =>
      colDef.field === columnId ? { ...colDef, hide: !colDef.hide } : colDef,
    );

    setColumns(newColumnData);
    setColumnDefs(updatedDefs);
  };

  function reorderColumnDefsBasedOnColumns(columnDefs, columns) {
    const idToIndex = new Map(columns?.map((col, index) => [col.id, index]));
    const defMap = new Map(columnDefs?.map((def) => [def.field, def]));

    const updatedColumnDefs = [];

    for (let i = 0; i < columns.length; i++) {
      const colId = columns[i].id;
      const def = defMap.get(colId);

      if (def) {
        const updatedDef = {
          ...def,
          col: def.col ? { ...def.col, orderIndex: i } : def.col,
          headerComponentParams: def.headerComponentParams
            ? {
                ...def.headerComponentParams,
                col: {
                  ...def.headerComponentParams.col,
                  orderIndex: i,
                },
              }
            : def.headerComponentParams,
        };
        updatedColumnDefs.push(updatedDef);
      }
    }

    // Add unmatched columnDefs at the end (if any)
    for (const def of columnDefs) {
      if (!idToIndex.has(def.field)) {
        updatedColumnDefs.push(def);
      }
    }

    return updatedColumnDefs;
  }

  useEffect(() => {
    if (!columns?.length || !columnDefs?.length) return;

    const updatedDefs = reorderColumnDefsBasedOnColumns(columnDefs, columns);
    setColumnDefs(updatedDefs);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [columns]);

  return (
    <>
      <Stack
        direction={"row"}
        gap={2.5}
        sx={(theme) => ({
          [theme.breakpoints.down("sm")]: { flexShrink: 0, marginLeft: "auto" },
        })}
      >
        <IconButton
          ref={filterRef}
          onClick={() => setOpenFilter(true)}
          size="small"
          sx={{
            color: "text.primary",
          }}
        >
          {hasValidFilters ? (
            <Badge
              variant="dot"
              color="error"
              overlap="circular"
              anchorOrigin={{ vertical: "top", horizontal: "right" }}
              sx={{
                "& .MuiBadge-badge": {
                  top: 1,
                  right: 1,
                },
              }}
            >
              <SvgColor
                src="/assets/icons/components/ic_filter.svg"
                sx={{ height: 14, width: 14 }}
              />
            </Badge>
          ) : (
            <SvgColor
              src="/assets/icons/components/ic_filter.svg"
              sx={{ height: 14, width: 14 }}
            />
          )}
        </IconButton>
        <IconButton
          ref={columnConfigureRef}
          onClick={() => setOpenColumnConfigure(true)}
          size="small"
          sx={{
            color: "text.primary",
          }}
        >
          <SvgColor
            sx={{
              height: 14,
              width: 14,
            }}
            src="/assets/icons/action_buttons/ic_column.svg"
          />
        </IconButton>
      </Stack>
      <ObjectFilterPanel
        anchorEl={filterRef?.current}
        open={openFilter}
        onClose={() => setOpenFilter(false)}
        filterFields={ISSUE_FILTER_FIELDS}
        currentFilters={activeFilters}
        onApply={setActiveFilters}
        basicOnly
        placement="bottom-end"
      />
      <ColumnDropdown
        open={openColumnConfigure}
        onClose={() => setOpenColumnConfigure(false)}
        anchorEl={columnConfigureRef?.current}
        columns={columns}
        onColumnVisibilityChange={onColumnVisibilityChange}
        setColumns={setColumns}
        defaultGrouping="Data columns"
      />
    </>
  );
};

export const RowActions = () => {
  const {
    selectedRows,
    handleCancelSelection,
    handleResolveAlerts,
    isResolving,
    selectedAll,
    totalRows,
    excludingIds,
    canManageAlerts,
  } = useAlertSheetView();

  const excludedCount =
    excludingIds instanceof Set
      ? excludingIds.size
      : excludingIds?.length || 0;
  const count = selectedAll
    ? Math.max(0, totalRows - excludedCount)
    : selectedRows.length;

  return (
    <SelectionBar
      count={count}
      onCancel={handleCancelSelection}
      actions={[
        {
          label: "Resolve issues",
          icon: "solar:check-circle-linear",
          onClick: handleResolveAlerts,
          disabled: isResolving || !canManageAlerts,
          tooltip: !canManageAlerts ? VIEWER_CANT_CREATE_ALERTS : undefined,
        },
      ]}
    />
  );
};

export default function Issues() {
  const theme = useTheme();
  const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.noHeaderBorder);
  const {
    columnDefs,
    gridRef,
    selectedRows,
    setColumns,
    setSelectedAll,
    setExcludingIds,
    handleClearSelection,
    selectedAll,
    setSelectedRows,
    totalRows,
    setTotalRows,
    searchQuery,
    onSearchQueryChange,
    setAlertRuleDetails,
    setGridRef,
    canManageAlerts,
  } = useAlertSheetView();
  const { openSheetView, handleProjectChange } = useAlertStore();
  const { activeFilters } = useAlertSheetFilterShallow();

  const timeoutRef = useRef(null);
  const agGridRef = useRef();

  const isPhone = useMediaQuery(theme.breakpoints.down("sm"));
  const shownColumnDefs = useMemo(
    () =>
      isPhone
        ? columnDefs?.map((def) => ({
            ...def,
            minWidth: Math.max(
              def.minWidth ?? 0,
              PHONE_COLUMN_MIN_WIDTH[def.field] ?? 0,
            ),
            ...(def.field === "actions" && {
              suppressKeyboardEvent: suppressIssueActionKeys,
            }),
          }))
        : columnDefs,
    [columnDefs, isPhone],
  );

  useEffect(() => {
    if (agGridRef.current) {
      setGridRef(agGridRef);
    }
  }, [setGridRef]);

  const debouncedSearchTerm = useDebounce(searchQuery, 300);

  const extractedFilterObject = useMemo(
    () => buildFilterParams(activeFilters),
    [activeFilters],
  );

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      sortable: false,
      filter: false,
      resizable: true,
      suppressHeaderMenuButton: true,
      suppressHeaderContextMenu: true,
    }),
    [],
  );

  const gridOptions = {
    pagination: false,
    ...(canManageAlerts
      ? { rowSelection: { mode: "multiRow", enableClickSelection: false } }
      : {}),
    suppressMultiSort: true,
  };

  const activeAlertIdRef = useRef(openSheetView);
  const alertControllersRef = useRef(new Set());
  activeAlertIdRef.current = openSheetView;

  useEffect(() => {
    activeAlertIdRef.current = openSheetView;
    const controllers = alertControllersRef.current;
    return () => {
      controllers.forEach((controller) => controller.abort());
      controllers.clear();
    };
  }, [openSheetView]);

  const pollControllerRef = useRef(null);

  // Reads the first page only, however many blocks the grid has loaded.
  const refreshRowsManual = useCallback(async () => {
    const api = gridRef?.current?.api;
    const poll = pollControllerRef.current;
    const isPolling = poll && !poll.signal.aborted;
    // A block the grid is loading is at least as fresh as this read.
    if (!api || isPolling || alertControllersRef.current.size > 0) return;

    const sortModel =
      gridRef?.current?.api
        ?.getColumnState()
        ?.filter((c) => c?.sort != null)
        ?.map(({ colId, sort }) => ({
          sort_by: colId,
          sort_direction: sort,
        }))?.[0] || {};

    const { sort_by, sort_direction } = sortModel;

    const controller = new AbortController();
    pollControllerRef.current = controller;
    try {
      const rawParams = {
        page_number: 0,
        page_size: ISSUES_BLOCK_SIZE,
        search_text: debouncedSearchTerm,
        sort_by: sort_by || undefined,
        sort_direction,
        ...extractedFilterObject,
      };
      const { data } = await axios.get(
        endpoints.project.getAlertDetails(openSheetView),
        {
          params: rawParams,
          signal: controller.signal,
          timeout: ISSUES_POLL_TIMEOUT_MS,
        },
      );
      if (controller.signal.aborted) return;

      const rows = data?.result?.logs?.results ?? [];
      const total = data?.result?.logs?.metadata?.total_rows;
      if (!Number.isInteger(total)) return;

      const newRows = rows.filter((row) => !api.getRowNode(row.id));
      const addIndex = rows.indexOf(newRows[0]);
      const isOneRun = newRows.every((row, i) => row === rows[addIndex + i]);
      const addedCount = total - api.getDisplayedRowCount();

      if (isOneRun && addedCount === newRows.length) {
        // Every row the grid is missing is on this page, at its own index.
        api.applyServerSideTransaction({
          update: rows.filter((row) => !newRows.includes(row)),
          ...(newRows.length > 0 && { add: newRows, addIndex }),
        });
      } else if (addedCount !== 0 || newRows.length < rows.length) {
        // Some are past this page, so the loaded rows no longer line up with
        // the server's. Drop them; the grid loads only the blocks in view.
        // While that leaves out the first block, none of these rows is known
        // but the count matches, so the next poll does not drop them again.
        api.refreshServerSide({ purge: true });
        api.setRowCount(total, true);
      }
      if (addedCount !== 0) setTotalRows(total);
    } catch (e) {
      if (controller.signal.aborted) return;
      logger.error("Failed to refresh rows", e);
    } finally {
      if (pollControllerRef.current === controller) {
        pollControllerRef.current = null;
      }
    }
  }, [
    debouncedSearchTerm,
    extractedFilterObject,
    gridRef,
    openSheetView,
    setTotalRows,
  ]);

  // Server-side dataSource
  const dataSource = useMemo(
    () => ({
      getRows: async (params) => {
        const requestedAlertId = openSheetView;
        if (!requestedAlertId) return;
        const { request } = params;
        const pageSize = request.endRow - request.startRow;
        const pageNumber = Math.floor(request.startRow / pageSize);
        const sortModel = request?.sortModel?.[0] || {};
        const { colId: sort_by, sort: sort_direction } = sortModel;

        const rawParams = {
          page_number: pageNumber,
          page_size: pageSize,
          search_text: debouncedSearchTerm,
          sort_by: sort_by || undefined,
          sort_direction,
          ...extractedFilterObject,
        };

        const controller = new AbortController();
        const controllers = alertControllersRef.current;
        controllers.add(controller);
        // A poll sent before this load may answer for an older sort or list.
        pollControllerRef.current?.abort();

        try {
          const { data } = await axios.get(
            endpoints.project.getAlertDetails(requestedAlertId),
            {
              params: rawParams,
              signal: controller.signal,
            },
          );
          const normalizedDetails = normalizeAlertDetail(data?.result);
          const responseAlertId = normalizedDetails?.id ?? data?.result?.id;
          const isStale =
            controller.signal.aborted ||
            activeAlertIdRef.current !== requestedAlertId ||
            (responseAlertId != null &&
              String(responseAlertId) !== String(requestedAlertId));
          if (isStale) {
            return;
          }

          const rows = data?.result?.logs?.results ?? [];

          //for column filtering and rearranging;
          setColumns(issueColumns);
          setAlertRuleDetails(normalizedDetails);

          if (data?.result?.project) {
            handleProjectChange(data.result.project);
          }

          params.success({
            rowData: rows,
            rowCount: data?.result?.logs?.metadata?.total_rows,
          });

          setTotalRows(data?.result?.logs?.metadata.total_rows ?? 0);

          const displayedNodes = [];
          params.api.forEachNode((node) => {
            if (node.displayed) {
              displayedNodes.push(node);
            }
          });
        } catch (error) {
          if (
            controller.signal.aborted ||
            activeAlertIdRef.current !== requestedAlertId
          ) {
            return;
          }
          params.fail();
        } finally {
          controllers.delete(controller);
        }
      },
      getRowId: (data) => data.id,
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [extractedFilterObject, debouncedSearchTerm, openSheetView],
  );

  const onSelectionChanged = useCallback(
    (event) => {
      if (event?.source === "apiSelectAll") {
        handleClearSelection();
        return;
      }

      if (!event) {
        if (timeoutRef?.current) {
          clearTimeout(timeoutRef.current);
        }
        timeoutRef.current = setTimeout(() => {
          setSelectedAll(false);
          setExcludingIds(new Set());
          handleClearSelection();
          gridRef?.current?.api?.deselectAll();
        }, 300);
        return;
      }

      const rowId = event.data?.id;

      if (selectedAll) {
        handleClearSelection();
        setExcludingIds((prev) => {
          const next = new Set(prev);
          if (!event?.node?.isSelected()) {
            next.add(rowId);
          } else {
            next.delete(rowId);
          }
          return next;
        });
      } else {
        setExcludingIds(new Set());
        const updatedSelectedRowsData = [...selectedRows];

        const rowIndex = updatedSelectedRowsData.findIndex(
          (row) => row?.id === rowId,
        );

        if (rowIndex === -1) {
          updatedSelectedRowsData.push(event.data);
        } else {
          updatedSelectedRowsData.splice(rowIndex, 1);
        }
        setSelectedRows(updatedSelectedRowsData);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
      selectedAll,
      selectedRows,
      handleClearSelection,
      setExcludingIds,
      setSelectedRows,
    ],
  );

  const onColumnChanged = useCallback(
    (params) => {
      if (
        (!params.finished && params.type === "columnMoved") ||
        params.source === "gridOptionsChanged"
      ) {
        return;
      }

      const newColumnOrder = params.api
        .getColumnState()
        .filter(
          ({ colId }) =>
            colId !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN &&
            colId !== "actions",
        );

      // Update columns with the new order based on newColumnOrder
      setColumns((prevColumns) => {
        // Create a new array with columns reordered based on newColumnOrder
        const reorderedColumns = newColumnOrder
          .map(({ colId }) => {
            const existingColumn = prevColumns.find(
              (col) => camelCase(col?.id) === colId,
            );
            return existingColumn || null;
          })
          .filter(Boolean);

        // Add any columns that might not be in the new order
        const remainingColumns = prevColumns.filter(
          (col) =>
            !newColumnOrder.some(({ colId }) => colId === camelCase(col.id)),
        );

        return [...reorderedColumns, ...remainingColumns];
      });
    },
    [setColumns],
  );

  useEffect(() => {
    return () => {
      if (timeoutRef.current) {
        clearTimeout(timeoutRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (!openSheetView) return undefined;
    // Runs every 10 s, and once when a hidden tab is shown again.
    const refreshIfVisible = () => {
      if (document.visibilityState === "hidden") return;
      refreshRowsManual();
    };
    const interval = setInterval(refreshIfVisible, 10000);
    document.addEventListener("visibilitychange", refreshIfVisible);
    return () => {
      clearInterval(interval);
      document.removeEventListener("visibilitychange", refreshIfVisible);
      pollControllerRef.current?.abort();
    };
  }, [openSheetView, refreshRowsManual]);

  return (
    <Stack gap={2}>
      <Stack
        direction={"row"}
        alignItems={"center"}
        justifyContent={"space-between"}
        // On a phone the issues panel is narrower than the 360px search box,
        // so the search shrinks to share the row with the filter and column
        // buttons, and anything that still does not fit wraps under it.
        sx={(theme) => ({
          [theme.breakpoints.down("sm")]: { flexWrap: "wrap", gap: "12px" },
        })}
      >
        <FormSearchField
          size="small"
          placeholder="Search"
          sx={{
            minWidth: "360px",
            [theme.breakpoints.down("sm")]: { minWidth: 0, flex: "1 1 200px" },
          }}
          searchQuery={searchQuery}
          onChange={(e) => onSearchQueryChange(e.target.value)}
        />
        {selectedAll || selectedRows?.length > 0 ? (
          <RowActions />
        ) : (
          <TableAction />
        )}
      </Stack>
      <Box
        className="ag-theme-quartz"
        sx={{
          height: "calc(100vh - 215px)",
          // Bound the grid viewport without shrinking columns; AG Grid keeps
          // the header and rows in sync as its own viewport scrolls.
          [theme.breakpoints.down("sm")]: {
            width: "100%",
            maxWidth: "100%",
            overflow: "hidden",
          },
        }}
      >
        <AgGridReact
          ref={agGridRef}
          theme={agTheme}
          columnDefs={shownColumnDefs}
          defaultColDef={defaultColDef}
          {...gridOptions}
          serverSideInitialRowCount={ISSUES_BLOCK_SIZE}
          rowModelType="serverSide"
          serverSideStoreType="partial"
          suppressContextMenu={true}
          cacheBlockSize={ISSUES_BLOCK_SIZE}
          serverSideDatasource={dataSource}
          suppressServerSideFullWidthLoadingRow={true}
          onRowSelected={onSelectionChanged}
          getRowId={({ data }) => data?.id}
          onCellClicked={(event) => {
            if (
              event.column.getColId() === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN
            ) {
              const selected = event.node.isSelected();
              event.node.setSelected(!selected);
            }
          }}
          onHeaderCellClicked={(event) => {
            if (event.column.colId === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN) {
              const displayedNodes = [];
              event.api.forEachNode((node) => {
                if (node.displayed) {
                  displayedNodes.push(node);
                }
              });
              const allSelected = displayedNodes.every((node) =>
                node.isSelected(),
              );

              if (allSelected) {
                event.api.deselectAll();
              } else {
                event?.api.selectAll();
              }
            }
          }}
          onColumnHeaderClicked={(event) => {
            if (event?.column?.colId !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN)
              return;

            if (totalRows <= 20) {
              const displayedNodes = [];
              event.api.forEachNode((node) => {
                if (node.displayed) {
                  displayedNodes.push(node);
                }
              });

              const allSelected = displayedNodes.every((node) =>
                node.isSelected(),
              );

              if (!allSelected) {
                event.api.deselectAll();
                handleClearSelection();
              } else {
                event.api.selectAll();
                const selectedNodes = [];
                event.api.forEachNode((node) => {
                  if (node.isSelected()) {
                    selectedNodes.push(node.data);
                  }
                });
                setSelectedRows(selectedNodes);
              }
            } else {
              if (selectedAll) {
                setSelectedAll(false);
                event.api.deselectAll();
                setExcludingIds(new Set());
                handleClearSelection();
              } else {
                setSelectedAll(true);
                event.api.selectAll();
                setExcludingIds(new Set());
                handleClearSelection();
              }
            }
          }}
          onColumnMoved={onColumnChanged}
        />
      </Box>
    </Stack>
  );
}
