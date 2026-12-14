import { Box, Button } from "@mui/material";
import { AgGridReact } from "ag-grid-react";
import type {
  ColDef,
  ColGroupDef,
  ColumnHeaderClickedEvent,
  GetMainMenuItemsParams,
  GridOptions,
  IRowNode,
  IServerSideDatasource,
  IServerSideGetRowsParams,
  MenuItemDef,
  RowClickedEvent,
  RowHeightParams,
} from "ag-grid-community";
import "src/utils/ag-grid-setup";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useParams } from "react-router";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { isEqual } from "lodash";
import { enqueueSnackbar } from "notistack";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import axios, { endpoints } from "src/utils/axios";
import { menuIcons } from "src/utils/MenuIconSet/svgIcons";
import { preventHeaderSelection } from "src/utils/utils";
import EvaluationDrawer from "src/sections/common/EvaluationDrawer/EvaluationDrawer";
import { APP_CONSTANTS, defaultRowHeightMapping } from "src/utils/constants";
import logger from "src/utils/logger";
import useWavesurferCache from "src/hooks/use-wavesurfer-cache";
import EditEvaluation from "src/sections/develop-detail/Evaluation/EditEvaluation";
import PdfPreviewDrawer from "src/components/PdfPreviewDrawer";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import SingleImageViewerProvider from "src/sections/develop-detail/Common/SingleImageViewer/SingleImageViewerProvider";
import CompositeEvalDialog from "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/CompositeEvalDialog";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";
import { INTERACTIVE_TABLE_PAGE_SIZE } from "src/config/runtime_limits";
import {
  useConfigureEvalStore,
  useEditColumnNameStore,
  useShowSummaryStore,
  useShowSummaryStoreShallow,
} from "../../develop-detail/states";
import EditColumnName from "../../develop-detail/DataTab/EditColumnName";
import ClassicExperimentDetailContextProvider from "../ExperimentContextProvider";
import { useExperimentDetailContext } from "../experiment-context";
import ExperimentBarDataRightSection from "../ExperimentBarRightSection/ExperimentBarDataRightSection";
import { ExperimentDataDefaultColDef, getEachColumnDef } from "./tableConfig";
import CustomExperimentGroupHeader from "./CustomExperimentGroupHeader";
import ExperimentDetailDrawer from "./ExperimentDetailDrawer";
import ExperimentStatusBar from "./ExperimentStatusBar";
import { toExcelLetters, shouldShowDiffModeButton } from "./Common";
import { isTerminalExperimentStatus } from "src/sections/experiment-detail/ExperimentData/Common";
import RenderCellRunningOptions from "./RenderCellRunningOptions";
import { useRerunColumnInExperimentStoreShallow } from "./states";
import {
  createExperimentRowsActionBudget,
  readExperimentColumnConfig,
  readExperimentRowsPage,
} from "./experiment_rows_read";
import "./ExperimentDataViewStyle.css";

interface LegacyCellClickWindow extends Window {
  __fileClick?: boolean;
  __audioClick?: boolean;
  __jsonViewerClick?: boolean;
  __reRunClick?: boolean;
  __imageClick?: boolean;
}

interface ColumnGroupInfo {
  id: string;
  name?: string;
  origin?: string;
}

interface RawColumnConfig {
  id: string;
  name?: string;
  origin_type?: string;
  originType?: string;
  data_type?: string;
  dataType?: string;
  is_base_column?: boolean;
  isBaseColumn?: boolean;
  isAgent?: boolean;
  isFinal?: boolean;
  source_id?: string;
  average_score?: number | null;
  averageScore?: number | null;
  group?: ColumnGroupInfo;
}

interface ExperimentColumnDef extends ColDef {
  col?: RawColumnConfig;
  originType?: string;
  headerComponentParams?: Record<string, unknown>;
}

interface ExperimentGroupDef extends ColGroupDef {
  children: ExperimentColumnDef[];
}

type GridColumnDef = ExperimentColumnDef | ExperimentGroupDef;

interface ExperimentRowsPayload {
  result?: {
    column_config?: RawColumnConfig[];
    columnConfig?: RawColumnConfig[];
    output_format?: string;
    outputFormat?: string;
    metadata?: {
      averageScore?: Record<string, unknown>;
      dataset?: string;
      total_rows?: number;
    };
  };
}

interface ClassicExperimentMeta {
  dataset?: string;
  total_rows?: number;
  averageScore?: Record<string, unknown>;
}

interface ClassicExperimentRow extends Record<string, unknown> {
  row_id?: string;
  index?: number | null;
}

interface ClassicExperimentDetails {
  id?: string;
  dataset_id?: string;
  [key: string]: unknown;
}

const DEFAULT_COLUMN_DEFS: ColDef[] = [
  { headerName: "Column 1", field: "name", flex: 1 },
  { headerName: "Column 2", field: "numberOfDatapoints", flex: 1 },
  { headerName: "Column 3", field: "numberOfExperiments", flex: 1 },
  { headerName: "Column 4", field: "numberOfOptimisations", flex: 1 },
];

const isGroupDef = (col: GridColumnDef): col is ExperimentGroupDef =>
  Array.isArray((col as ExperimentGroupDef).children);

/**
 * Classic Experiment Data grid fallback used when the backend does not expose
 * the canonical Runs-V2 catalog (`runs` / `runs_has_more`) on
 * `GET /model-hub/experiments/v2/<id>/`.
 */
function ClassicExperimentDataViewInner() {
  const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.dataGridPadded);
  const { experimentId } = useParams<{ experimentId: string }>();
  const {
    setEvaluateOpen,
    evaluateOpen,
    diffMode,
    setFetchingData,
    experimentDetailColumnSize,
    setExperimentGridRef,
    showAllColumns,
    viewAllPrompts,
  } = useExperimentDetailContext();

  // Separate query key from DSX `useExperimentDetail` (`["experiment", id]`)
  // so the classic fallback does not collide with its rejected Runs-V2 query.
  const { data: experimentData } = useQuery<
    { data?: { result?: ClassicExperimentDetails } },
    Error,
    ClassicExperimentDetails | undefined
  >({
    queryKey: ["experiment-classic-detail", experimentId],
    queryFn: () =>
      axios.get(endpoints.develop.experiment.getExperimentDetails(experimentId)),
    enabled: Boolean(experimentId),
    select: (res) => res?.data?.result,
    refetchOnWindowFocus: false,
  });

  const [experimentSearch, setExperimentSearch] = useState("");
  const gridApiRef = useRef<AgGridReact | null>(null);
  const isRefreshingColumns = useRef<boolean | null>(null);
  const columnCountRef = useRef(0);

  const [experimentStatus, setExperimentStatus] = useState<string | null>(
    null,
  );
  const [columnDefs, setColumnDefs] =
    useState<GridColumnDef[]>(DEFAULT_COLUMN_DEFS);
  const showSummary = useShowSummaryStoreShallow(
    (s: { showSummary: string[] }) => s.showSummary,
  );

  const [expandRow, setExpandRow] = useState<ClassicExperimentRow | null>(null);
  const [columnConfig, setColumnConfig] = useState<RawColumnConfig[]>([]);
  const [experimentMeta, setExperimentMeta] =
    useState<ClassicExperimentMeta | null>(null);
  const [pinnedBottomRowData, setPinnedBottomRowData] = useState<
    Record<string, string>[]
  >([]);
  const [columnAvgs, setColumnAvgs] = useState<
    { id: string; value: unknown }[]
  >([]);
  const [allRows, setAllRows] = useState<IRowNode<ClassicExperimentRow>[]>([]);
  const [totalRows, setTotalRows] = useState(0);
  const [readError, setReadError] = useState<string | null>(null);
  const queryClient = useQueryClient();

  preventHeaderSelection();

  const {
    clearWaveSurferCache,
    getWaveSurferInstance,
    removeWaveSurferInstance,
    storeWaveSurferInstance,
    updateWaveSurferInstance,
  } = useWavesurferCache();

  const { mutate: onRerun } = useMutation({
    mutationFn: ({ columnId, rowId }: { columnId: string; rowId: string }) =>
      axios.post(
        endpoints.develop.experiment.reRunExperimentCell(experimentId),
        {
          cells: [{ column_id: columnId, row_id: rowId }],
          failed_only: true,
        },
      ),
    onSuccess: () => {
      gridApiRef.current?.api?.refreshServerSide({});
      enqueueSnackbar("Experiment cell re-run successfully initiated", {
        variant: "success",
      });
    },
  });

  useEffect(() => {
    return () => {
      clearWaveSurferCache();
    };
  }, [clearWaveSurferCache]);

  useEffect(() => {
    setAllRows([]);
    columnCountRef.current = 0;
    isRefreshingColumns.current = null;
    setColumnDefs(DEFAULT_COLUMN_DEFS);
  }, [experimentId]);

  const {
    data: columnConfigData,
    isError: isColumnConfigError,
    refetch: refetchExperimentColumns,
  } = useQuery<ExperimentRowsPayload>({
    queryFn: ({ signal }) =>
      readExperimentColumnConfig(
        ({
          signal: requestSignal,
          timeout,
        }: {
          signal: AbortSignal;
          timeout: number;
        }) =>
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
    queryKey: ["experiment-classic-column-config", experimentId],
    refetchOnWindowFocus: false,
    refetchOnMount: true,
    refetchOnReconnect: false,
    enabled: Boolean(experimentId),
    retry: false,
  });

  const storeAllDisplayedRows = useCallback(() => {
    if (!gridApiRef.current?.api) return;

    const newRows: IRowNode<ClassicExperimentRow>[] = [];
    gridApiRef.current.api.forEachNode((node) => {
      if (node.displayed) {
        newRows.push(node as IRowNode<ClassicExperimentRow>);
      }
    });

    setAllRows((prev) => {
      if (newRows.length === 0) return prev;

      const mergedMap = new Map<string, IRowNode<ClassicExperimentRow>>();
      prev.forEach((row) => {
        const id = row.data?.row_id;
        if (id !== undefined) mergedMap.set(id, row);
      });
      newRows.forEach((row) => {
        const id = row.data?.row_id;
        if (id !== undefined) mergedMap.set(id, row);
      });

      const mergedArray = Array.from(mergedMap.values());
      if (mergedArray.length !== prev.length) {
        return mergedArray;
      }

      const prevMap = new Map(prev.map((row) => [row.data?.row_id, row]));
      const hasChanges = newRows.some(
        (newRow) => !isEqual(prevMap.get(newRow.data?.row_id), newRow),
      );

      return hasChanges ? mergedArray : prev;
    });
  }, []);

  const processColumnsInGroup = useCallback(
    (columnsInGroup: ExperimentColumnDef[], summaryState: string[]) => {
      return columnsInGroup
        .filter((col) => {
          if (col?.col?.name?.includes("-reason")) {
            const findInShowSummary = summaryState?.find(
              (v) => v === col?.col?.group?.id,
            );
            return findInShowSummary !== undefined;
          }
          return true;
        })
        .map((col) => ({
          ...col,
          width: 300,
          headerComponentParams: {
            ...col.headerComponentParams,
            isGrouped: true,
          },
          headerClass: "child-column-header",
        }));
    },
    [],
  );

  const setColumnData = useCallback(
    (data: ExperimentRowsPayload, setCols = true) => {
      const columns =
        data?.result?.column_config || data?.result?.columnConfig || [];
      setColumnConfig(columns);

      const columnsByGroup: Record<string, ExperimentColumnDef[]> = {};
      for (const eachCol of columns) {
        if (eachCol?.group?.id) {
          if (!columnsByGroup[eachCol.group.id]) {
            columnsByGroup[eachCol.group.id] = [];
          }
          columnsByGroup[eachCol.group.id].push(
            getEachColumnDef(
              eachCol,
              getWaveSurferInstance,
              storeWaveSurferInstance,
              removeWaveSurferInstance,
              updateWaveSurferInstance,
              onRerun,
            ),
          );
        }
      }

      for (const groupId of Object.keys(columnsByGroup)) {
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

      const columnMap: GridColumnDef[] = [];
      const commonHeaderClass = "custom-header";
      const singleBaseColumns: ExperimentColumnDef[] = [];
      const singleNonBaseColumns: ExperimentColumnDef[] = [];
      const groupedColumns: ExperimentGroupDef[] = [];

      Object.values(columnsByGroup).forEach((columnsInGroup) => {
        const col = columnsInGroup?.[0];
        const isBaseColumn = col?.col?.is_base_column || col?.col?.isBaseColumn;
        const originType =
          col?.originType || col?.col?.origin_type || col?.col?.originType;
        const isExperimentType =
          originType === "experiment" || originType === "Experiment";
        const isEvalType =
          originType === "evaluation" || originType === "Evaluation";

        if (columnsInGroup.length === 1 && !isExperimentType && !isEvalType) {
          if (isBaseColumn) {
            singleBaseColumns.push(col);
          } else {
            singleNonBaseColumns.push(col);
          }
        } else {
          let children = processColumnsInGroup(columnsInGroup, showSummary);
          children = viewAllPrompts
            ? children
            : children.filter(
                (child) => !(child?.col?.isAgent && !child?.col?.isFinal),
              );
          if (children.length > 0 && children[0].col?.group) {
            groupedColumns.push({
              headerName: children[0].col.group.name,
              headerGroupComponent: CustomExperimentGroupHeader,
              children,
              headerGroupComponentParams: {
                group: children[0].col.group,
              },
              headerClass: commonHeaderClass,
            });
          }
        }
      });

      columnMap.push(...singleBaseColumns);
      columnMap.push(...groupedColumns);
      if (showAllColumns) {
        columnMap.push(...singleNonBaseColumns);
      }

      const columnWithHeadAndIndex = columnMap.map((col) => {
        if (isGroupDef(col) && col.children.length > 0) {
          let letterIndex = 0;
          for (let i = 0; i < col.children.length; i += 1) {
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

      if (setCols) {
        setColumnDefs(columnWithHeadAndIndex);
        columnCountRef.current = columns.length;
      }

      const filteredColumns: ExperimentColumnDef[] = columnMap.flatMap(
        (col) => {
          if (isGroupDef(col)) {
            return col.children.filter((child) => {
              const avg = child?.col?.average_score ?? child?.col?.averageScore;
              return avg !== null && avg !== undefined;
            });
          }
          const avg = col?.col?.average_score ?? col?.col?.averageScore;
          return avg !== null && avg !== undefined ? [col] : [];
        },
      );

      const pinnedRow: Record<string, string> = {};
      filteredColumns.forEach((col) => {
        const avg = col.col?.average_score ?? col.col?.averageScore;
        if (col.field && avg !== null && avg !== undefined) {
          pinnedRow[col.field] = `Average: ${avg.toFixed(2)}%`;
        }
      });

      setPinnedBottomRowData([pinnedRow]);

      const averages = Object.entries(
        data?.result?.metadata?.averageScore || {},
      ).map(([id, value]) => ({ id, value }));
      setColumnAvgs(averages);
    },
    [
      getWaveSurferInstance,
      onRerun,
      processColumnsInGroup,
      removeWaveSurferInstance,
      showAllColumns,
      showSummary,
      storeWaveSurferInstance,
      updateWaveSurferInstance,
      viewAllPrompts,
    ],
  );

  const refreshColumns = useCallback(() => {
    queryClient.invalidateQueries({
      queryKey: ["experiment-classic-column-config", experimentId],
      type: "all",
    });
  }, [experimentId, queryClient]);

  const refreshDatasetColumns = useCallback(() => {
    queryClient.invalidateQueries({
      queryKey: ["dataset-column-config", experimentMeta?.dataset],
      type: "all",
    });
  }, [experimentMeta?.dataset, queryClient]);

  const refreshGrid = useCallback(
    (options?: Record<string, unknown> | null, refreshCols?: boolean) => {
      if (gridApiRef.current?.api) {
        gridApiRef.current.api.refreshServerSide(options ?? {});
      }
      if (refreshCols) {
        refreshColumns();
        refreshDatasetColumns();
      }
    },
    [refreshColumns, refreshDatasetColumns],
  );

  const refreshRowsManual = useCallback(async () => {
    if (!gridApiRef.current?.api) return;

    const cacheState = gridApiRef.current.api.getCacheBlockState();
    if (!cacheState) return;

    const totalPages = Object.keys(cacheState).length;
    const actionBudget = createExperimentRowsActionBudget();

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
    columnCountRef.current = newColumnCount;

    for (let p = 0; p < totalPages; p += 1) {
      try {
        const result = await readExperimentRowsPage(
          ({ signal, timeout }: { signal: AbortSignal; timeout: number }) =>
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
          gridApiRef.current.api.applyServerSideTransaction({ update: rows });
        }
        setReadError(null);
      } catch (error) {
        logger.warn(`Error refreshing page ${p}:`, error);
        setReadError(QUERY_FAILED_RETRY_MESSAGE);
        isRefreshingColumns.current = null;
        break;
      }
    }
  }, [experimentId, diffMode, refetchExperimentColumns]);

  useEffect(() => {
    const interval = setInterval(() => {
      if (isRefreshingColumns.current) {
        refreshRowsManual();
      }
    }, 10000);
    return () => clearInterval(interval);
  }, [refreshRowsManual]);

  const menuList = useCallback((params: GetMainMenuItemsParams) => {
    const extraMenuItems: MenuItemDef[] = [];

    const appendEvalItems = (column: RawColumnConfig | undefined) => {
      const colOriginType = column?.origin_type || column?.originType;
      if (colOriginType === "Evaluation" || colOriginType === "evaluation") {
        const { showSummary: summaryIds, toggleSummary } =
          useShowSummaryStore.getState();
        extraMenuItems.push({
          name: summaryIds.includes(column?.group?.id)
            ? "Hide Reasoning"
            : "Show Reasoning",
          action: () => {
            toggleSummary({ id: column?.group?.id });
          },
          icon: menuIcons["Show Reasoning"],
        });
        extraMenuItems.push({
          name: "Configure Eval",
          action: () => {
            useConfigureEvalStore.setState({
              configureEval: {
                id: column?.group?.id,
                evalType: "user",
              },
            });
          },
          icon: menuIcons["Configure Eval"],
        });
        extraMenuItems.push({
          name: "Edit Column Name",
          action: () => {
            useEditColumnNameStore.setState({
              editColumnName: column,
            });
          },
          icon: menuIcons["Edit Column Name"],
        });
      }
    };

    if (params.columnGroup) {
      const children = params.columnGroup.getLeafColumns();
      if (children && children.length > 0) {
        const firstColDef = children[0]?.getColDef?.() as
          | ExperimentColumnDef
          | undefined;
        appendEvalItems(firstColDef?.col);
      }
      return extraMenuItems;
    }

    const colDef = params?.column?.getColDef?.() as
      | ExperimentColumnDef
      | undefined;
    if (!colDef) {
      return extraMenuItems;
    }

    appendEvalItems(colDef.col);
    return extraMenuItems;
  }, []);

  const gridOptions = useMemo<GridOptions>(
    () => ({
      tooltipShowDelay: 0,
      enableBrowserTooltips: false,
      getRowStyle: (params) => {
        if (params.node.rowPinned === "bottom") {
          return { height: "30px !important" };
        }
        return undefined;
      },
    }),
    [],
  );

  const getRowHeight = useCallback(
    (params: RowHeightParams) => {
      return params.node.rowPinned === "bottom"
        ? 40
        : (
            defaultRowHeightMapping as Record<
              string,
              { height?: number } | undefined
            >
          )[experimentDetailColumnSize]?.height;
    },
    [experimentDetailColumnSize],
  );

  const allColumnOptions = useMemo(() => {
    return columnConfig.reduce<
      {
        headerName: string | undefined;
        field: string;
        originType: string | undefined;
        dataType: string | undefined;
      }[]
    >((acc, curr) => {
      const currOriginType = curr?.origin_type || curr?.originType;
      if (
        currOriginType !== "evaluation" &&
        currOriginType !== "experiment" &&
        !curr?.name?.startsWith("Experiment")
      ) {
        acc.push({
          headerName: curr.name,
          field: curr.id,
          originType: currOriginType,
          dataType: curr?.data_type || curr?.dataType,
        });
      }
      return acc;
    }, []);
  }, [columnConfig]);

  const handleRowClick = useCallback(
    (params: RowClickedEvent<ClassicExperimentRow>) => {
      const legacyWindow = window as LegacyCellClickWindow;
      if (legacyWindow.__fileClick) {
        legacyWindow.__fileClick = false;
        return;
      }
      if (legacyWindow.__audioClick) {
        legacyWindow.__audioClick = false;
        return;
      }
      if (legacyWindow.__jsonViewerClick) {
        legacyWindow.__jsonViewerClick = false;
        return;
      }
      if (legacyWindow.__reRunClick) {
        legacyWindow.__reRunClick = false;
        return;
      }
      if (legacyWindow.__imageClick) {
        legacyWindow.__imageClick = false;
        return;
      }

      const target = params.event?.target as HTMLElement | null;
      if (
        target?.closest(".audio-control-btn") ||
        target?.closest(".wrapper") ||
        target?.closest(".render-meta")
      ) {
        return;
      }

      if (params?.rowPinned !== "bottom") {
        if (
          target?.closest(
            `.ag-cell[col-id="${APP_CONSTANTS.AG_GRID_SELECTION_COLUMN}"]`,
          )
        ) {
          const selected = params.node.isSelected();
          params.node.setSelected(!selected);
          return;
        }

        const newExpandRow: ClassicExperimentRow = {
          ...(params.data ?? {}),
          index: params.rowIndex,
        };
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

  const handleColumnHeaderClick = useCallback(
    (event: ColumnHeaderClickedEvent) => {
      const colId =
        "getColId" in event.column ? event.column.getColId() : undefined;
      if (colId === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN && event.api) {
        const displayedNodes: IRowNode[] = [];
        event.api.forEachNode((node) => {
          if (node.displayed) displayedNodes.push(node);
        });
        const allSelected = displayedNodes.every((node) => node.isSelected());
        if (allSelected) {
          event.api.deselectAll();
        } else {
          event.api.selectAll();
        }
      }
    },
    [],
  );

  useEffect(() => {
    if (!columnConfigData) return;
    setColumnData(columnConfigData, true);
    setColumnConfig(
      columnConfigData?.result?.column_config ||
        columnConfigData?.result?.columnConfig ||
        [],
    );
  }, [columnConfigData, setColumnData]);

  useEffect(() => {
    setExperimentGridRef(gridApiRef.current);
  }, [setExperimentGridRef]);

  const dataSource = useMemo<IServerSideDatasource>(
    () => ({
      getRows: async (params: IServerSideGetRowsParams) => {
        setFetchingData(true);
        const startRow = params.request.startRow ?? 0;
        const endRow = params.request.endRow ?? INTERACTIVE_TABLE_PAGE_SIZE;
        const pageSize = endRow - startRow;
        const pageNumber = Math.floor(startRow / pageSize);

        try {
          const result = await readExperimentRowsPage(
            ({ signal, timeout }: { signal: AbortSignal; timeout: number }) =>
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

          const rows = result.table;
          const metadata = result.metadata;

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
    [
      experimentId,
      diffMode,
      setFetchingData,
      experimentSearch,
      storeAllDisplayedRows,
    ],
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

  const selectedSourceId = useRerunColumnInExperimentStoreShallow(
    (state: { selectedSourceId: string | null }) => state.selectedSourceId,
  );
  const setSelectedSourceId = useRerunColumnInExperimentStoreShallow(
    (state: { setSelectedSourceId: (id: string | null) => void }) =>
      state.setSelectedSourceId,
  );

  return (
    <Box
      className="ag-theme-quartz"
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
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
          mb: (theme) => theme.spacing(1),
        }}
      >
        <FormSearchField
          size="small"
          placeholder="Search"
          searchQuery={experimentSearch}
          onChange={(e: React.ChangeEvent<HTMLInputElement>) =>
            setExperimentSearch(e.target.value)
          }
          sx={{ width: "300px" }}
        />

        <ExperimentBarDataRightSection
          gridApiRef={gridApiRef}
          outputFormat={
            columnConfigData?.result?.output_format ||
            columnConfigData?.result?.outputFormat
          }
          experimentData={experimentData}
          onAddEvaluations={() => setEvaluateOpen(true)}
        />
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

      {experimentData?.dataset_id && (
        <EvaluationDrawer
          open={evaluateOpen}
          onClose={() => setEvaluateOpen(false)}
          allColumns={allColumnOptions?.filter(
            (col) => col?.originType !== "evaluation",
          )}
          refreshGrid={refreshGrid}
          module="experiment"
          id={experimentData.dataset_id}
          showAdd
          showTest
          runLabel="Add & Run"
        />
      )}

      <Box
        className="experiment-view-grid"
        sx={{
          flex: 1,
          minHeight: 0,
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
            getRowId={({ data }) => String(data.row_id)}
            theme={agTheme}
            onRowClicked={handleRowClick}
            suppressColumnMoveAnimation={true}
          />
        </SingleImageViewerProvider>
      </Box>

      <EditEvaluation
        onSuccess={() => {
          refreshGrid(null, true);
          refetchExperimentColumns();
        }}
        module="update-experiment"
      />
      <PdfPreviewDrawer />
      <RenderCellRunningOptions
        sourceId={selectedSourceId}
        open={Boolean(selectedSourceId)}
        gridApiRef={gridApiRef}
        onClose={() => {
          setSelectedSourceId(null);
        }}
      />
      <EditColumnName
        onSuccess={() => {
          refreshGrid(null, true);
          refetchExperimentColumns();
        }}
      />
    </Box>
  );
}

export default function ClassicExperimentDataView() {
  return (
    <ClassicExperimentDetailContextProvider>
      <ClassicExperimentDataViewInner />
    </ClassicExperimentDetailContextProvider>
  );
}
