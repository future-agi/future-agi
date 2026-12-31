import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import "src/styles/clean-data-table.css";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { Box, useTheme } from "@mui/material";
import TestDetailSideDrawer from "src/sections/test-detail/TestDetailDrawer/TestDetailSideDrawer";
import {
  resetState,
  useTestDetailSideDrawerStoreShallow,
} from "src/sections/test-detail/states";
import PropTypes from "prop-types";
import { ShowComponent } from "src/components/show";
import NoRowsOverlay from "src/sections/project-detail/CompareDrawer/NoRowsOverlay";
import NumberQuickFilterPopover from "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover";
import { applyQuickFilters } from "src/sections/projects/LLMTracing/common";
import CursorGridPagination from "src/sections/projects/LLMTracing/CursorGridPagination";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { ROW_HEIGHT } from "src/theme/sizes";
import useFitHeight from "src/hooks/use-fit-height";
import ProjectCallsEmptyState from "./CallLogsEmptyState";
import CallLogsNotices from "./CallLogsNotices";
import { callLogsSelectionMeta, selectedTraceIds } from "./callLogsSelection";
import { useCallLogsColumns } from "./useCallLogsColumns";
import { useCallLogsPages } from "./useCallLogsPages";

// A grid that does not fit to the window hands useFitHeight no element, so it
// never measures and the grid keeps its fixed height.
const NO_FIT_REF = { current: null };

const CELL_HEIGHT_MAP = {
  Short: ROW_HEIGHT.default,
  Medium: 52,
  Large: 68,
  "Extra Large": 88,
};

const CallLogsGrid = React.forwardRef(function CallLogsGrid(
  {
    id,
    params = {},
    onRowClicked = () => {},
    module = "simulate",
    // The agent version whose calls to list; a project's calls have none.
    versionId,
    onConfigLoaded = () => {},
    enabled = true,
    onSelectionChanged,
    // Richer selection callback used by LLMTracingView's simulator branch
    // to decide when to show the "select all matching filter" banner.
    onSelectionMeta,
    cellHeight = "Short",
    columnVisibility,
    onColumnsChange,
    hideDrawer = false,
    showErrors = false,
    setExtraFilters,
    // The project's voice call list (LLMTracingView) fills the window down to
    // its pagination, as the trace and span grids beside it do. Other hosts
    // (agent call logs, the add-items dialog) keep the fixed height.
    fitToWindow = false,
    // Each page as the server sent it (its count and metadata), for a host
    // that says above the list what it holds (a list narrowed to a topic).
    onPageLoaded,
  },
  forwardedRef,
) {
  const theme = useTheme();
  const gridThemeParams = useMemo(
    () => ({
      columnBorder: false,
      headerColumnBorder: false,
      wrapperBorder: { width: 0 },
      wrapperBorderRadius: 0,
      rowBorder: { width: 1, color: theme.palette.divider },
      headerFontSize: "12px",
      headerFontWeight: 500,
      headerBackgroundColor: "transparent",
      headerTextColor: theme.palette.text.primary,
      rowHoverColor: theme.palette.action.hover,
    }),
    [theme],
  );
  const agTheme = useAgThemeWith(gridThemeParams);
  const [, setEvalFocus, removeEvalFocus] = useUrlState("evalFocus", false);
  const gridRef = useRef(null);
  const rootRef = useRef(null);
  /* Fill to the bottom of the window from wherever the grid starts. */
  const fitHeight = useFitHeight(fitToWindow ? rootRef : NO_FIT_REF);

  // Highlight the row whose detail drawer is open (mirrors TraceGrid).
  const { testDetailDrawerOpen } = useTestDetailSideDrawerStoreShallow(
    (state) => ({
      testDetailDrawerOpen: state.testDetailDrawerOpen,
    }),
  );
  const activeCallId =
    testDetailDrawerOpen?.id || testDetailDrawerOpen?.trace_id || null;
  const getRowStyle = useCallback(
    (params) => {
      const rowId = params.data?.id || params.data?.trace_id;
      if (rowId && activeCallId && rowId === activeCallId) {
        return {
          backgroundColor: theme.palette.action.selected,
          cursor: "pointer",
        };
      }
      return { cursor: "pointer" };
    },
    [activeCallId, theme.palette.action.selected],
  );

  const [openQuickFilter, setOpenQuickFilter] = useState(null);

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      sortable: false,
      filter: false,
      resizable: true,
      suppressHeaderMenuButton: true,
      suppressHeaderContextMenu: true,
      minWidth: 180,
      cellStyle: {
        padding: "0px",
        display: "flex",
        alignItems: "center",
      },
      ...(setExtraFilters && {
        cellRendererParams: {
          applyQuickFilters: applyQuickFilters(
            setExtraFilters,
            setOpenQuickFilter,
          ),
        },
      }),
    }),
    [setExtraFilters],
  );

  useEffect(() => {
    return () => resetState();
  }, []);

  const calls = useCallLogsPages({
    module,
    id,
    versionId,
    params,
    enabled,
    onPageLoaded,
  });
  const { data, page, pageLimit, readMessage, refreshRows, autoRefreshRows } =
    calls;
  const { columnDefs, onColumnMoved } = useCallLogsColumns({
    module,
    id,
    enabled,
    rows: calls.rows,
    isLoading: calls.showLoadingSkeletons,
    config: data?.config,
    columnVisibility,
    onConfigLoaded,
    onColumnsChange,
  });

  useImperativeHandle(
    forwardedRef,
    () => ({
      deselectAll: () => gridRef.current?.api?.deselectAll(),
      refresh: refreshRows,
      autoRefresh: autoRefreshRows,
      // Read api lazily so callers always hit the live grid instance,
      // not a null captured at forwardRef-mount time.
      get api() {
        return gridRef.current?.api;
      },
    }),
    [autoRefreshRows, refreshRows],
  );

  const handleSelectionChanged = (event) => {
    const selectedRows = event.api.getSelectedRows();
    onSelectionChanged(selectedTraceIds(selectedRows));
    onSelectionMeta?.(
      callLogsSelectionMeta({
        selectedRows,
        pageRowCount: calls.rows.length,
        page,
        pageLimit,
        provenNext: calls.provenNext,
        count: data?.count,
        countIsLowerBound: data?.count_is_lower_bound,
      }),
    );
  };

  return (
    <Box
      ref={rootRef}
      sx={{
        height: fitToWindow && fitHeight ? `${fitHeight}px` : "78vh",
        display: "flex",
      }}
    >
      <Box
        className="ag-theme-alpine"
        sx={{
          flex: 1,
          height: "100%",
          display: "flex",
          flexDirection: "column",
          "& .ag-cell-wrapper": {
            flex: "1 !important",
            height: "100%",
          },
          "& .ag-cell-wrapper > span": {
            height: "100%",
          },
        }}
      >
        <CallLogsNotices
          paused={calls.cursorContinuationPaused}
          onContinue={calls.continueCursorSearch}
          readMessage={readMessage}
        />
        {/* Grid fills available space */}
        <Box sx={{ flex: 1, minHeight: 0 }}>
          <AgGridReact
            ref={gridRef}
            className="clean-data-table"
            theme={agTheme}
            rowHeight={CELL_HEIGHT_MAP[cellHeight] || 40}
            columnDefs={columnDefs}
            onColumnMoved={onColumnMoved}
            defaultColDef={defaultColDef}
            rowData={calls.rows}
            loading={false}
            suppressServerSideFullWidthLoadingRow={true}
            rowSelection={
              onSelectionChanged
                ? { mode: "multiRow", enableClickSelection: false }
                : undefined
            }
            selectionColumnDef={
              onSelectionChanged
                ? { pinned: true, lockPinned: true }
                : undefined
            }
            pagination={false}
            noRowsOverlayComponent={() => {
              if (calls.cursorContinuationPaused) return null;
              if (calls.isProjectEmpty && !showErrors)
                return <ProjectCallsEmptyState projectId={id} />;
              return NoRowsOverlay(
                readMessage ||
                  (showErrors ? "No error found" : "No calls found"),
              );
            }}
            getRowStyle={getRowStyle}
            onCellClicked={(params) => {
              const colDef = params?.column?.getColDef?.();
              const sourceColumn = colDef?.context?.sourceColumn;
              const isEvalCell =
                sourceColumn?.groupBy === "Evaluation Metrics" ||
                String(colDef?.field || "").startsWith("eval_outputs.");
              if (isEvalCell) {
                setEvalFocus(true);
              } else {
                removeEvalFocus();
              }
            }}
            onRowClicked={(params) => {
              // A grey placeholder names no call to open.
              if (calls.showLoadingSkeletons) return;
              onRowClicked(params, page, pageLimit);
            }}
            onSelectionChanged={
              onSelectionChanged ? handleSelectionChanged : undefined
            }
          />
        </Box>
        <ShowComponent condition={!hideDrawer && module === "project"}>
          <TestDetailSideDrawer
            origin="project"
            drawerQueryKey={calls.queryKey.slice(0, -1)}
          />
        </ShowComponent>
        <ShowComponent condition={!hideDrawer && module === "simulate"}>
          <TestDetailSideDrawer
            drawerQueryKey={calls.queryKey.slice(0, -1)}
            origin={"agent-definition"}
          />
        </ShowComponent>

        <NumberQuickFilterPopover
          open={Boolean(openQuickFilter)}
          filterData={openQuickFilter}
          onClose={() => setOpenQuickFilter(null)}
          setFilters={setExtraFilters}
        />

        <CursorGridPagination {...calls.pagination} />
      </Box>
    </Box>
  );
});

export default CallLogsGrid;

CallLogsGrid.propTypes = {
  id: PropTypes.string,
  versionId: PropTypes.string,
  module: PropTypes.string,
  params: PropTypes.object,
  onRowClicked: PropTypes.func,
  onConfigLoaded: PropTypes.func,
  enabled: PropTypes.bool,
  onSelectionChanged: PropTypes.func,
  onSelectionMeta: PropTypes.func,
  cellHeight: PropTypes.string,
  columnVisibility: PropTypes.array,
  onColumnsChange: PropTypes.func,
  hideDrawer: PropTypes.bool,
  showErrors: PropTypes.bool,
  setExtraFilters: PropTypes.func,
  fitToWindow: PropTypes.bool,
  onPageLoaded: PropTypes.func,
};
