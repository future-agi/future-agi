import { Box, Button } from "@mui/material";
import { AgGridReact } from "ag-grid-react";
import "src/utils/ag-grid-setup";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import axios, { endpoints } from "src/utils/axios";
import { useParams } from "react-router";
import { ExperimentDataDefaultColDef, getEachColumnDef } from "src/sections/experiment-detail-classic/ExperimentData/tableConfig";
import CustomExperimentGroupHeader from "src/sections/experiment-detail-classic/ExperimentData/CustomExperimentGroupHeader";
import ExperimentDetailDrawer from "src/sections/experiment-detail-classic/ExperimentData/ExperimentDetailDrawer";
import { useExperimentDetailContext } from "src/sections/experiment-detail-classic/experiment-context";
import { menuIcons } from "src/utils/MenuIconSet/svgIcons";
import { preventHeaderSelection } from "src/utils/utils";
import "src/sections/experiment-detail-classic/ExperimentData/ExperimentDataViewStyle.css";
import ExperimentStatusBar from "src/sections/experiment-detail-classic/ExperimentData/ExperimentStatusBar";
import { defaultRowHeightMapping } from "src/utils/constants";
import ExperimentBarDataRightSection from "src/sections/experiment-detail-classic/ExperimentBarRightSection/ExperimentBarDataRightSection";
import logger from "src/utils/logger";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import useWavesurferCache from "src/hooks/use-wavesurfer-cache";
import { toExcelLetters, shouldShowDiffModeButton } from "src/sections/experiment-detail-classic/ExperimentData/Common";
import { isTerminalExperimentStatus } from "src/sections/experiment-detail/ExperimentData/Common";

import {
  useShowSummaryStore,
  useShowSummaryStoreShallow,
} from "src/sections/develop-detail/states";
import { isEqual } from "lodash";
import PdfPreviewDrawer from "src/components/PdfPreviewDrawer";
import { APP_CONSTANTS } from "src/utils/constants";
import FormSearchField from "src/components/FormSearchField/FormSearchField";

import { enqueueSnackbar } from "notistack";
import SingleImageViewerProvider from "src/sections/develop-detail/Common/SingleImageViewer/SingleImageViewerProvider";
import CompositeEvalDialog from "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/CompositeEvalDialog";
import { useGetExperimentDetails } from "src/hooks/useGetExperimentDetails";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";
import {
  createExperimentRowsActionBudget,
  readExperimentColumnConfig,
  readExperimentRowsPage,
} from "src/sections/experiment-detail-classic/ExperimentData/experiment_rows_read";
import { INTERACTIVE_TABLE_PAGE_SIZE } from "src/config/runtime_limits";
import EvaluationDrawer from "src/sections/common/EvaluationDrawer/EvaluationDrawer";
import ClassicHttpActions, {
  useClassicHttpCellRetry,
} from "src/sections/develop-detail/_compat/sections/experiment-detail-classic/ClassicHttpRetry";
import { httpSourcesOf } from "src/sections/experiment-detail-classic/httpRetryModel";
// Constants
// const RefreshStatus = ["Running", "NotStarted", "ExperimentEvaluation"]; // Status values that trigger refresh

const defaultColumnDefs = [
  {
    headerName: "Column 1",
    field: "name",
    flex: 1,
  },
  {
    headerName: "Column 2",
    field: "numberOfDatapoints",
    flex: 1,
  },
  {
    headerName: "Column 3",
    field: "numberOfExperiments",
    flex: 1,
  },
  {
    headerName: "Column 4",
    field: "numberOfOptimisations",
    flex: 1,
  },
];
/**
 * ExperimentDataView Component - Displays experiment data in a grid
 * J09 restores EvaluationDrawer for pre-existing experiment evaluation groups.
 *
 * L3 (the capability contract), dev's page as the launch shows it: dev's Configure Eval,
 * Edit Column Name, the column-level Re
 * run dialog and Download (dev's CSV has none of a V2 experiment's outputs or
 * scores) are hidden (post-launch items). Show/Hide Reasoning, search,
 * polling, the row drawer and the failed-cell re-run (rerun-cells {cells,
 * failed_only}) stay. Diff mode is not a launch option: dev's
 * shouldShowDiffModeButton reads camelCase columnId / experimentType /
 * promptConfigs, the V2 detail answers in snake_case, so the toggle never
 * shows (as on dev; walk check a-diff-toggle-present = 0).
 */
function ExperimentDataView() {
  const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.dataGridPadded);
  // URL and Context Hooks
  const { experimentId } = useParams();
  const {
    diffMode,
    evaluateOpen,
    setEvaluateOpen,
    setFetchingData,
    experimentDetailColumnSize,
    setExperimentGridRef,
    showAllColumns,
    viewAllPrompts,
  } = useExperimentDetailContext();
  const { data: experimentData } = useGetExperimentDetails(experimentId);
  const [experimentSearch, setExperimentSearch] = useState("");
  // const columnConfigureRef = useRef(null);
  // const resizerRef = useRef(null);
  // const [cellHeight, setCellHeight] = useState("Short");
  // Refs

  const gridApiRef = useRef(null);
  const isRefreshingColumns = useRef(null);
  const columnCountRef = useRef(0);

  // State management
  const [experimentStatus, setExperimentStatus] = useState(null);
  const [columnDefs, setColumnDefs] = useState(defaultColumnDefs);
  const showSummary = useShowSummaryStoreShallow((s) => {
    return s.showSummary;
  });

  const [expandRow, setExpandRow] = useState(null);
  const [columnConfig, setColumnConfig] = useState([]);
  const [experimentMeta, setExperimentMeta] = useState(null);
  const [pinnedBottomRowData, setPinnedBottomRowData] = useState([]);
  const [columnAvgs, setColumnAvgs] = useState([]);
  const [allRows, setAllRows] = useState([]);
  const [columnsInitialized, setColumnsInitialized] = useState(false);
  const [totalRows, setTotalRows] = useState(0);
  const [readError, setReadError] = useState(null);
  const queryClient = useQueryClient();

  // Prevent text selection in grid headers
  preventHeaderSelection();

  const {
    clearWaveSurferCache,
    getWaveSurferInstance,
    removeWaveSurferInstance,
    storeWaveSurferInstance,
    updateWaveSurferInstance,
  } = useWavesurferCache();

  const { mutate: onRerun } = useMutation({
    mutationFn: ({ columnId, rowId }) =>
      axios.post(
        endpoints.develop.experiment.reRunExperimentCell(experimentId),
        {
          cells: [{ column_id: columnId, row_id: rowId }],
          failed_only: true,
        },
      ),
    onSuccess: () => {
      gridApiRef?.current?.api?.refreshServerSide({});
      enqueueSnackbar("Experiment cell re-run successfully initiated", {
        variant: "success",
      });
    },
  });

  // SRC S1b: an HTTP source's output cell asks before it is sent again (the
  // endpoint may already have processed the earlier request); other cells
  // keep the classic retry. Columns are built once, so they call a stable
  // function that reads the current experiment and column config.
  const httpSources = useMemo(
    () => httpSourcesOf(experimentData),
    [experimentData],
  );
  const httpCellRetry = useClassicHttpCellRetry({
    experimentId,
    sources: httpSources,
    columns: columnConfig,
    readCell: ({ columnId, rowId }) =>
      gridApiRef.current?.api?.getRowNode?.(rowId)?.data?.[columnId],
    onSent: () => gridApiRef?.current?.api?.refreshServerSide({}),
  });
  const rerunCellRef = useRef(null);
  rerunCellRef.current = (cell) => {
    if (!httpCellRetry.request(cell)) onRerun(cell);
  };
  const handleRerunCell = useCallback(
    (cell) => rerunCellRef.current?.(cell),
    [],
  );

  useEffect(() => {
    // Return a cleanup function to clear cache on component unmount
    return () => {
      clearWaveSurferCache();
    };
  }, [clearWaveSurferCache]); // Dependency array includes the stable callback

  // Reset state when experiment changes
  useEffect(() => {
    // Reset state when experiment changes
    setColumnsInitialized(false);
    setAllRows([]);
    columnCountRef.current = 0;
    isRefreshingColumns.current = null;
    // to show default loading
    setColumnDefs(defaultColumnDefs);
  }, [experimentId]);

  const {
    data: columnConfigData,
    isError: isColumnConfigError,
    refetch: refetchExperimentColumns,
  } = useQuery({
    queryFn: ({ signal }) =>
      readExperimentColumnConfig(
        ({ signal: requestSignal, timeout }) =>
          axios.get(
            endpoints.develop.experiment.experimentDetail(experimentId),
            {
              signal: requestSignal,
              timeout,
              params: { column_config_only: true },
            },
          ),
        signal,
      ),
    queryKey: ["experiment-column-config", experimentId],
    refetchOnWindowFocus: false,
    refetchOnMount: true,
    refetchOnReconnect: false,
    enabled: !!experimentId,
    retry: false,
  });
  // Memoize storeAllDisplayedRows to prevent recreation on every render
  const storeAllDisplayedRows = useCallback(() => {
    if (!gridApiRef.current?.api) return;

    const newRows = [];
    gridApiRef.current.api.forEachNode((node) => {
      if (node.displayed) {
        newRows.push(node);
      }
    });

    setAllRows((prev) => {
      // Early return if no new rows
      if (newRows.length === 0) return prev;

      const mergedMap = new Map();

      // Use unique row ID instead of rowIndex
      prev.forEach((row) => {
        const id = row.data?.row_id;
        if (id !== undefined) {
          mergedMap.set(id, row);
        }
      });

      newRows.forEach((row) => {
        const id = row.data?.row_id;
        if (id !== undefined) {
          mergedMap.set(id, row);
        }
      });

      // Only update state if there are actual changes
      const mergedArray = Array.from(mergedMap.values());
      if (mergedArray.length !== prev.length) {
        return mergedArray;
      }

      // Check if any rows actually changed
      const prevMap = new Map(prev.map((row) => [row.data?.row_id, row]));
      const hasChanges = newRows.some(
        (newRow) => !isEqual(prevMap.get(newRow.data?.row_id), newRow),
      );

      return hasChanges ? mergedArray : prev;
    });
  }, []);

  // Helper function to process columns in a group
  const processColumnsInGroup = useCallback((columnsInGroup, summaryState) => {
    return columnsInGroup
      .filter((col) => {
        // Skip reason columns unless they should be shown
        if (col?.col?.name?.includes("-reason")) {
          const findInShowSummary = summaryState?.find(
            (v) => v === col?.col?.group?.id,
          );

          return findInShowSummary !== undefined;
        }
        return true;
      })
      .map((col) => {
        return {
          ...col,
          // headerTooltip: col?.headerTooltip || col?.headerName || col?.col?.name,
          width: 300,
          headerComponentParams: {
            ...col.headerComponentParams,
            isGrouped: true,
          },
          headerClass: "child-column-header",
        };
      });
  }, []);

  // Process column data - with stability fixes while maintaining original refresh mechanism
  const setColumnData = useCallback(
    (data, setCols = true, _skipColumnCountCheck = false) => {
      // Extract data once to avoid multiple accesses
      const columns = data?.result?.column_config || data?.result?.columnConfig;
      // const rows = data?.result?.table || [];

      setColumnConfig(columns);

      // Setup for column groups and refresh tracking
      const columnsByGroup = {};

      // Process each column for refreshing and grouping
      for (const eachCol of columns) {
        // Group columns
        if (eachCol?.group?.id) {
          if (!columnsByGroup[eachCol?.group?.id]) {
            columnsByGroup[eachCol?.group?.id] = [];
          }
          columnsByGroup[eachCol?.group?.id].push(
            getEachColumnDef(
              eachCol,
              getWaveSurferInstance,
              storeWaveSurferInstance,
              removeWaveSurferInstance,
              updateWaveSurferInstance,
              handleRerunCell,
            ),
          );
        }
      }

      for (const groupId in columnsByGroup) {
        const cols = columnsByGroup[groupId] ?? [];

        columnsByGroup[groupId] = [...cols].sort((a, b) => {
          const nameA = a?.headerName ?? "";
          const nameB = b?.headerName ?? "";

          const baseA = nameA.replace(/-reason.*/, "");
          const baseB = nameB.replace(/-reason.*/, "");

          if (baseA !== baseB) {
            return baseA.localeCompare(baseB);
          }

          const aIsReason = nameA.endsWith("-reason");
          const bIsReason = nameB.endsWith("-reason");

          if (aIsReason && !bIsReason) return 1;
          if (!aIsReason && bIsReason) return -1;

          return 0;
        });
      }

      // Process grouped columns - organize in order: base columns, grouped columns, other columns
      const columnMap = [];
      const commonHeaderClass = "custom-header";

      // Separate single and grouped columns
      const singleBaseColumns = [];
      const singleNonBaseColumns = [];
      const groupedColumns = [];
      Object.entries(columnsByGroup).forEach(([_, columnsInGroup]) => {
        const col = columnsInGroup?.[0];
        const isBaseColumn = col?.col?.is_base_column || col?.col?.isBaseColumn;
        const originType =
          col?.originType || col?.col?.origin_type || col?.col?.originType;
        const isExperimentType =
          originType === "experiment" || originType === "Experiment";

        const isEvalType =
          originType === "evaluation" || originType === "Evaluation";
        if (columnsInGroup.length === 1 && !isExperimentType && !isEvalType) {
          // Single column without experiment/evaluation origin - treat as single
          if (isBaseColumn) {
            singleBaseColumns.push(col);
          } else {
            singleNonBaseColumns.push(col);
          }
        } else {
          let children = processColumnsInGroup(columnsInGroup, showSummary);

          // Hide only agent columns where is_final is false
          // Show all other columns
          children = viewAllPrompts
            ? children
            : children.filter(
                (child) => !(child?.col?.is_agent && !child?.col?.is_final),
              );
          if (children.length > 0) {
            groupedColumns.push({
              headerName: children[0].col.group.name,
              headerGroupComponent: CustomExperimentGroupHeader,
              children,
              width: 300,
              headerGroupComponentParams: {
                group: children[0].col.group,
              },
              headerTooltip: children[0].col.name,
              headerClass: commonHeaderClass,
            });
          }
        }
      });
      // Add columns in order: base columns, grouped columns, then non-base columns (if showAllColumns)
      columnMap.push(...singleBaseColumns);
      columnMap.push(...groupedColumns);
      if (showAllColumns) {
        columnMap.push(...singleNonBaseColumns);
      }

      const columnWithHeadAndIndex = columnMap.map((col) => {
        if (col?.children?.length > 0) {
          let letterIndex = 0;

          for (let i = 0; i < col.children.length; i++) {
            const child = col.children[i];
            const colOrigin = child?.col?.group?.origin;
            const colOriginType = child?.col?.origin_type;
            const childName = child?.col?.name ?? child?.headerName ?? "";
            const isReasonColumn =
              childName.includes("-reason") ||
              colOriginType === "evaluation_reason";
            const isBaseEvalColumn =
              colOrigin === "Evaluation" && !child?.col?.source_id;

            const skipLetter =
              colOrigin === "Dataset" ||
              isReasonColumn ||
              isBaseEvalColumn ||
              (colOrigin === "Evaluation" && col.children.length === 1);
            const letter = skipLetter ? "" : toExcelLetters(letterIndex++);

            child.headerComponentParams = {
              ...child.headerComponentParams,
              head: letter,
              index: letterIndex,
            };
          }
        }
        return col;
      });

      // IMPORTANT: Only update the column definitions if we need to
      // This ensures column stability
      if (setCols) {
        setColumnDefs(columnWithHeadAndIndex);
        setColumnsInitialized(true);
        columnCountRef.current = columns.length;
      }

      // Update rows with proper replacement to avoid duplicates
      // setAllRows(rows);

      // Calculate averages for bottom pinned row
      const filteredColumns = columnMap.flatMap((col) =>
        col.children
          ? col.children.filter((child) => {
              const avg = child?.col?.average_score ?? child?.col?.averageScore;
              return avg !== null && avg !== undefined;
            })
          : (() => {
                const avg = col?.col?.average_score ?? col?.col?.averageScore;
                return avg !== null && avg !== undefined;
              })()
            ? [col]
            : [],
      );

      const pinnedRow = {};
      filteredColumns.forEach((col) => {
        if (col.field) {
          const avgValue = `${(col.col.average_score ?? col.col.averageScore).toFixed(2)}%`;
          pinnedRow[col.field] = `Average: ${avgValue}`;
        }
      });

      setPinnedBottomRowData([pinnedRow]);

      const averages = Object.entries(
        data?.result?.metadata?.averageScore || {},
      ).map(([id, value]) => ({
        id,
        value,
      }));

      setColumnAvgs(averages);
    },
    [
      showSummary,
      processColumnsInGroup,
      columnsInitialized,
      showAllColumns,
      viewAllPrompts,
    ],
  );

  // Refresh grid function
  const refreshGrid = (options = {}, refreshCols) => {
    if (gridApiRef.current?.api) {
      gridApiRef.current.api.refreshServerSide(options ?? {});
    }
    if (refreshCols) {
      refreshColumns();
      refreshDatasetColumns();
    }
  };

  // Refresh rows manually - optimized with column stability while keeping original polling
  const refreshRowsManual = useCallback(async () => {
    if (!gridApiRef?.current?.api) return;

    const cacheState = gridApiRef.current.api.getCacheBlockState();
    if (!cacheState) return;

    const totalPages = Object.keys(cacheState).length;

    const actionBudget = createExperimentRowsActionBudget();

    // need to update cache; the remaining row pages share this same action.
    const columnsResult = await refetchExperimentColumns();
    if (columnsResult.isError) {
      setReadError(QUERY_FAILED_RETRY_MESSAGE);
      isRefreshingColumns.current = null;
      return;
    }
    const columnsData = columnsResult.data;

    const newColumnCount =
      (columnsData?.result?.column_config || columnsData?.result?.columnConfig)
        ?.length || 0;
    // Update columnCountRef to track changes
    columnCountRef.current = newColumnCount;

    // MATCH ORIGINAL REFRESH BEHAVIOR: Process each page sequentially
    for (let p = 0; p < totalPages; p++) {
      try {
        const result = await readExperimentRowsPage(
          ({ signal, timeout }) =>
            axios.get(
              endpoints.develop.experiment.experimentDetail(experimentId),
              {
                signal,
                timeout,
                params: {
                  current_page_index: p,
                  page_size: INTERACTIVE_TABLE_PAGE_SIZE,
                  get_diff: diffMode,
                },
              },
            ),
          undefined,
          {
            pageSize: INTERACTIVE_TABLE_PAGE_SIZE,
            timeoutMs: actionBudget.remainingMs(),
          },
        );

        const rows = result.table;
        setExperimentStatus(result.status ?? null);
        isRefreshingColumns.current = !isTerminalExperimentStatus(
          result.status,
        );

        if (gridApiRef.current?.api) {
          // Apply server-side transaction exactly as in original code
          const transaction = { update: rows };
          if (gridApiRef.current?.api) {
            gridApiRef.current.api.applyServerSideTransaction(transaction);
          }
        }
        // Process column data
        setReadError(null);
      } catch (error) {
        logger.warn(`Error refreshing page ${p}:`, error);
        setReadError(QUERY_FAILED_RETRY_MESSAGE);
        isRefreshingColumns.current = null;
        break;
      }
    }
  }, [experimentId, diffMode, refetchExperimentColumns]);

  // POLLING: Keep the original interval behavior exactly as in the original code
  useEffect(() => {
    const interval = setInterval(() => {
      if (isRefreshingColumns.current) {
        refreshRowsManual();
      }
    }, 10000);

    return () => clearInterval(interval);
  }, [diffMode, refreshRowsManual]);

  // Menu configurations
  // Menu configurations - updated to handle both columns and column groups
  const menuList = useCallback((params) => {
    const extraMenuItems = [];

    // Handle column group menus
    if (params.columnGroup) {
      const children = params.columnGroup.getLeafColumns();
      if (children && children.length > 0) {
        const firstChild = children[0];
        const column = firstChild?.getColDef()?.col;

        const colOriginType = column?.origin_type || column?.originType;
        if (colOriginType === "Evaluation" || colOriginType === "evaluation") {
          const { showSummary, toggleSummary } = useShowSummaryStore.getState();
          extraMenuItems.push({
            name: showSummary.includes(column?.group?.id)
              ? "Hide Reasoning"
              : "Show Reasoning",
            action: () => {
              toggleSummary({ id: column?.group?.id });
            },
            icon: menuIcons["Show Reasoning"],
          });
        }
      }
      return extraMenuItems;
    }

    // Handle regular column menus
    if (!params?.column || !params.column.colDef) {
      return extraMenuItems;
    }

    const column = params.column.colDef.col;

    const colOriginType2 = column?.origin_type || column?.originType;
    if (colOriginType2 === "Evaluation" || colOriginType2 === "evaluation") {
      const { showSummary, toggleSummary } = useShowSummaryStore.getState();
      extraMenuItems.push({
        name: showSummary.includes(column?.group?.id)
          ? "Hide Reasoning"
          : "Show Reasoning",
        action: () => {
          toggleSummary({ id: column?.group?.id });
        },
        icon: menuIcons["Show Reasoning"],
      });
    }

    return [...extraMenuItems];
  }, []);

  // Post-process popup styling
  // const postProcessPopup = useCallback((params) => {
  //   if (params.type !== "columnMenu") return;

  //   const ePopup = params.ePopup;
  //   ePopup.style.backgroundColor = "#fff";
  //   ePopup.style.borderRadius = "12px";
  //   ePopup.style.border = "none";

  //   const elements = ePopup.querySelectorAll('span[data-ref="eName"]');
  //   elements.forEach((element) => {
  //     if (
  //       element.textContent.trim() === "Show Summary" ||
  //       element.textContent.trim() === "Hide Summary"
  //     ) {
  //       element.style.color = "#7857FC";
  //     }
  //     element.style.fontWeight = 400;
  //   });
  // }, []);

  // Grid options configuration
  const gridOptions = useMemo(
    () => ({
      tooltipShowDelay: 0,
      enableBrowserTooltips: false,
      getRowStyle: (params) => {
        if (params.node.rowPinned === "bottom") {
          return { height: "30px !important" };
        }

        return null;
      },
    }),
    [],
  );

  // Memoize getRowHeight to prevent recreation on every render
  const getRowHeight = useCallback(
    (params) => {
      return params.node.rowPinned === "bottom"
        ? 40
        : defaultRowHeightMapping[experimentDetailColumnSize]?.height;
    },
    [experimentDetailColumnSize],
  );

  // J09: reuse the legacy mapping options for experiment-scoped evaluation groups.
  const allColumnOptions = useMemo(
    () =>
      columnConfig
        .filter((column) => {
          const origin = column.origin_type ?? column.originType;
          return (
            origin !== "evaluation" &&
            origin !== "experiment" &&
            !column.name?.startsWith("Experiment")
          );
        })
        .map((column) => ({
          headerName: column.name,
          field: column.id,
          originType: column.origin_type ?? column.originType,
          dataType: column.data_type ?? column.dataType,
        })),
    [columnConfig],
  );
  // Handler for row clicks
  const handleRowClick = useCallback(
    (params) => {
      // Prevent actions when audio is clicked
      // Access window properties dynamically to avoid TypeScript errors
      if (window["__fileClick"]) {
        window["__fileClick"] = false;
        return;
      }
      if (window["__audioClick"]) {
        window["__audioClick"] = false;
        return;
      }
      if (window["__jsonViewerClick"]) {
        window["__jsonViewerClick"] = false;
        return;
      }
      if (window["__reRunClick"]) {
        window["__reRunClick"] = false;
        return;
      }
      if (window.__imageClick) return (window.__imageClick = false);

      const target = params.event?.target;

      // Skip if clicking on specific controls
      if (
        target?.closest(".audio-control-btn") ||
        target?.closest(".wrapper") ||
        target?.closest(".render-meta")
      ) {
        return;
      }

      // Handle bottom pinned rows differently
      if (params?.rowPinned !== "bottom") {
        // Handle checkbox column clicks
        if (
          params.event.target.closest(
            `.ag-cell[col-id="${APP_CONSTANTS.AG_GRID_SELECTION_COLUMN}"]`,
          )
        ) {
          const selected = params.node.isSelected();
          params.node.setSelected(!selected);
          return;
        }

        // Expand row details - only update if actually changed
        const newExpandRow = {
          ...params.data,
          index: params.rowIndex,
        };

        // Avoid unnecessary state updates if the same row is clicked
        const prevRowKey = expandRow?.row_id;
        const newRowKey = newExpandRow.row_id;
        if (
          prevRowKey !== newRowKey ||
          expandRow?.index !== newExpandRow.index
        ) {
          setExpandRow(newExpandRow);
        }
      }
    },
    [expandRow],
  );

  // Handler for column header clicks
  const handleColumnHeaderClick = useCallback((event) => {
    if (
      event.column.colId === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN &&
      event.api
    ) {
      const displayedNodes = [];
      event.api.forEachNode((node) => {
        if (node.displayed) {
          displayedNodes.push(node);
        }
      });

      const allSelected = displayedNodes.every((node) => node.isSelected());

      if (allSelected) {
        event.api.deselectAll();
      } else {
        event.api.selectAll();
      }
    }
  }, []);

  useEffect(() => {
    if (!columnConfigData) return;
    setColumnData(columnConfigData, true);
    setColumnConfig(
      columnConfigData?.result?.column_config ||
        columnConfigData?.result?.columnConfig,
    );
  }, [
    columnConfigData,
    setColumnConfig,
    showSummary,
    showAllColumns,
    setColumnData,
  ]);

  const refreshColumns = () => {
    queryClient.invalidateQueries({
      queryKey: ["experiment-column-config", experimentId],
      type: "all",
    });
  };

  const refreshDatasetColumns = () => {
    queryClient.invalidateQueries({
      queryKey: ["dataset-column-config", experimentMeta?.dataset],
      type: "all",
    });
  };
  useEffect(() => {
    setExperimentGridRef(gridApiRef?.current);
  }, [gridApiRef, setExperimentGridRef]);

  // Data source configuration with column stability while maintaining refresh behavior
  const dataSource = useMemo(
    () => ({
      getRows: async (params) => {
        setFetchingData(true);

        const { request } = params;
        const pageSize = request.endRow - request.startRow;
        const pageNumber = Math.floor(request.startRow / pageSize);

        try {
          const result = await readExperimentRowsPage(
            ({ signal, timeout }) =>
              axios.get(
                endpoints.develop.experiment.experimentDetail(experimentId),
                {
                  signal,
                  timeout,
                  params: {
                    current_page_index: pageNumber,
                    page_size: pageSize,
                    get_diff: diffMode,
                    search: experimentSearch,
                  },
                },
              ),
            undefined,
            { pageSize },
          );

          // Set column data with the appropriate flags
          // setColumnData(data);
          const rows = result.table;
          const metadata = result.metadata;

          // Update experiment metadata
          setExperimentMeta(metadata);
          setTotalRows(metadata.total_rows);
          setExperimentStatus(result.status ?? null);
          isRefreshingColumns.current = !isTerminalExperimentStatus(
            result.status,
          );
          setReadError(null);
          params.success({
            rowData: rows,
            rowCount: metadata?.total_rows,
          });
          storeAllDisplayedRows();
        } catch (error) {
          logger.error("Error fetching experiment data:", error);
          isRefreshingColumns.current = null;
          setReadError(QUERY_FAILED_RETRY_MESSAGE);
          params.fail();
        } finally {
          setFetchingData(false);
        }
      },
    }),
    [experimentId, diffMode, setFetchingData, experimentSearch],
  );

  const outputColumnIds = useMemo(
    () =>
      columnConfig
        .filter((col) => {
          const ot = (col?.origin_type || col?.originType || "").toLowerCase();
          return ot === "experiment" || ot === "run_prompt" || ot === "agent";
        })
        .map((col) => col.id),
    [columnConfig],
  );

  const gridContext = useMemo(
    () => ({ experimentStatus, outputColumnIds }),
    [experimentStatus, outputColumnIds],
  );

  // Status bar configuration
  const statusBar = useMemo(
    () => ({
      statusPanels: [
        {
          statusPanel: ExperimentStatusBar,
          align: "left",
          statusPanelParams: { columnAvgs },
        },
      ],
    }),
    [columnAvgs],
  );
  return (
    <Box
      className="ag-theme-quartz"
      sx={{
        flex: 1,
        paddingX: "12px",
        height: "100%",
        overflowY: "hidden",
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: (theme) => theme.spacing(2),
          // px: (theme) => theme.spacing(1.5),
          mb: (theme) => theme.spacing(1),
        }}
      >
        <FormSearchField
          size="small"
          placeholder="Search"
          searchQuery={experimentSearch}
          onChange={(e) => setExperimentSearch(e.target.value)}
          sx={{ width: "300px" }}
        />

        {/* <TableFilterOptions
          columnConfigureRef={columnConfigureRef}
          // setDevelopFilterOpen={setDevelopFilterOpen}
          // setOpenColumnConfigure={setOpenColumnConfigure}
          // setSearchQuery={setSearchQuery}
          resizerRef={resizerRef}
          gridApiRef={gridApiRef}
          setCellHeight={(key) => setCellHeight(key)}
          hideSearch
          // hideRowHeight
          hideColumnView
          hideFilter
          isData={gridApiRef?.current?.api?.getDisplayedRowCount?.() || 0}
        /> */}
        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
          {/* SRC S1b: HTTP experiments only (renders nothing otherwise). */}
          <ClassicHttpActions
            experimentId={experimentId}
            detail={experimentData}
            onSent={() => gridApiRef?.current?.api?.refreshServerSide({})}
          />
          <ExperimentBarDataRightSection
            onAddEvaluations={() => setEvaluateOpen(true)}
            gridApiRef={gridApiRef}
            outputFormat={
              columnConfigData?.result?.output_format ||
              columnConfigData?.result?.outputFormat
            }
            experimentData={experimentData}
          />
        </Box>
      </Box>
      {(readError || isColumnConfigError) && (
        <Box
          role="alert"
          sx={{
            px: 1.5,
            py: 0.75,
            mb: 1,
            color: "warning.main",
            bgcolor: "warning.lighter",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          {readError || QUERY_FAILED_RETRY_MESSAGE}
          <Button
            size="small"
            onClick={() => {
              if (isColumnConfigError) {
                refetchExperimentColumns();
                return;
              }
              setReadError(null);
              gridApiRef.current?.api?.refreshServerSide({ purge: false });
            }}
          >
            Retry
          </Button>
        </Box>
      )}
      {evaluateOpen && experimentData?.dataset_id ? (
        <EvaluationDrawer
          open={evaluateOpen}
          onClose={() => setEvaluateOpen(false)}
          allColumns={allColumnOptions}
          refreshGrid={refreshGrid}
          onSuccess={() => refreshGrid({}, true)}
          module="experiment"
          allowRescore={false}
          id={experimentData.dataset_id}
          editDatasetId={
            experimentData.snapshot_dataset_id || experimentData.dataset_id
          }
          showAdd
          showTest
        />
      ) : null}

      {/* Detail drawer for expanded rows */}
      <ExperimentDetailDrawer
        open={Boolean(expandRow)}
        onClose={() => setExpandRow(null)}
        row={expandRow}
        columnConfig={columnConfig}
        allRows={allRows}
        setExpandRow={setExpandRow}
        totalCount={totalRows}
        setAllRows={setAllRows}
        refreshGrid={refreshGrid}
        diffMode={diffMode}
        showDiffModeButton={shouldShowDiffModeButton(experimentData)}
      />

      {/* Main grid */}
      <Box
        className="experiment-view-grid"
        sx={{
          height: "100%",
        }}
      >
        <SingleImageViewerProvider>
          <CompositeEvalDialog />
          <AgGridReact
            rowHeight={defaultRowHeightMapping["Short"]?.height}
            getRowHeight={getRowHeight}
            ref={gridApiRef}
            columnDefs={columnDefs}
            onColumnHeaderClicked={handleColumnHeaderClick}
            defaultColDef={ExperimentDataDefaultColDef}
            paginationAutoPageSize={true}
            suppressRowClickSelection={true}
            paginationPageSizeSelector={false}
            suppressServerSideFullWidthLoadingRow={true}
            serverSideInitialRowCount={INTERACTIVE_TABLE_PAGE_SIZE}
            rowModelType="serverSide"
            isApplyServerSideTransaction={() => true}
            serverSideDatasource={dataSource}
            maxBlocksInCache={10}
            pagination={false}
            cacheBlockSize={INTERACTIVE_TABLE_PAGE_SIZE}
            statusBar={statusBar}
            context={gridContext}
            pinnedBottomRowData={pinnedBottomRowData}
            gridOptions={gridOptions}
            getMainMenuItems={menuList}
            debounceVerticalScrollbar={true}
            // postProcessPopup={postProcessPopup}
            getRowId={({ data }) => data.row_id}
            theme={agTheme}
            onRowClicked={handleRowClick}
            suppressColumnMoveAnimation={true}
          />
        </SingleImageViewerProvider>
      </Box>
      <PdfPreviewDrawer />
      {httpCellRetry.dialog}
    </Box>
  );
}

export default ExperimentDataView;
