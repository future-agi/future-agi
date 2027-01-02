import { formatExactMoney } from "src/sections/common/format/money";
import { gridWritesClassic } from "src/sections/develop/realBackendCaps";
import {
  isDevelopEndpointOffered,
  usesClassicDatasetWrites,
} from "src/sections/develop-detail/DataTab/dataAccessGate";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  lazy,
  Suspense,
} from "react";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import {
  useDevelopFilterStore,
  useDevelopSearchStore,
  useEditCellStoreShallow,
  useProcessingStore,
} from "src/sections/develop-detail/states";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import { Alert, Box, Checkbox, Skeleton } from "@mui/material";
import { commentGridKey } from "src/api/develop/comment-grid";
import "./developDataGrid.css";
import {
  getDatasetQueryKey,
  getDatasetQueryOptions,
} from "src/api/develop/develop-detail";
import {
  isCancelledError,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useParams } from "react-router";
import { useSearchParams } from "react-router-dom";
import { openAddData } from "src/sections/common/AddData/addDataStore";
import AssignDialog from "src/sections/common/Collab/AssignDialog";
import { assignRowOrSay } from "src/sections/common/Collab/collabOffer";
import { commentDeepLink } from "src/sections/common/Collab/commentModel";
import { translateCellDeepLink } from "src/sections/common/Collab/fieldCollabModel";
import { collabSystemColumns } from "./DataGrid/collabColumnDefs";
import { withExpressionColumnDef } from "../AddColumn/Expression/expressionColumnDef";
import { COLLAB_COLUMN } from "./DataGrid/collabColumns";

const COLLAB_COLUMN_IDS = Object.values(COLLAB_COLUMN);
import useDatasetAccess from "src/sections/common/Access/useDatasetAccess";
import {
  columnActionMenuItems,
  DATASET_TYPES,
  DUMMY_ROWS,
  enhanceCol,
  getColumnConfig,
  getDatasetViewOptions,
  getTypeDefinitions,
  toGridColumnDefs,
  onCellValueChangedWrapper,
} from "./common";
import {
  applyPendingCellWrites,
  getCellWriteDatasetVersion,
  getCellWriteQueueStatus,
  subscribeCellWriteQueue,
} from "./cellWriteQueue";
import { postProcessDatasetPopup } from "./DataGrid/postProcessDatasetPopup";
import JsonCellEditor from "./DoubleClickEditCell/JsonCellEditor";
import usePhone from "src/sections/common/ux/usePhone";
import TextCellEditor from "./DoubleClickEditCell/TextCellEditor";
import DataTabLayout from "./DataTabLayout";
import { getGridSnapshotWarning } from "src/sections/develop/snapshotSizeWarning";
import { DatasetReadError } from "./DatasetNotFound";
import { defaultRowHeightMapping } from "src/utils/constants";
import {
  useDatasetOriginStore,
  useDevelopCellHeight,
  useDevelopSelectedRowsStore,
  useShowSummaryStoreShallow,
} from "../states";
// Lazy loaded modals/drawers
const EditColumnName = lazy(() => import("./EditColumnName"));
const EditColumnType = lazy(() => import("./EditColumnType"));
const ConfirmDeleteColumn = lazy(() => import("./DeleteColumn"));
const RerunDependentColumns = lazy(() => import("./RerunDependentColumns"));
const AddEvaluationFeeback = lazy(
  () => import("./AddEvaluationFeeback/AddEvaluationFeeback"),
);
const ImprovePrompt = lazy(() => import("./ImprovePrompt/ImprovePrompt"));
const DoubleClickEditCell = lazy(
  () => import("./DoubleClickEditCell/DoubleClickEditCell"),
);
import { useDevelopDetailContext } from "../Context/DevelopDetailContext";
import { isGridApiLive } from "src/utils/gridApi";
import logger from "src/utils/logger";
import PropTypes from "prop-types";
import axios, { endpoints } from "src/utils/axios";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import DataTabStatusBar from "./DataTabStatusBar";
import {
  addParamAction,
  gridViewOnly,
  resolveDevelopDatasetAccess,
} from "./dataAccessGate";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useDevelopDatasetList } from "src/api/develop/develop-detail";
import { useEvalsList } from "src/sections/common/EvaluationDrawer/getEvalsList";
import { AudioPlaybackProvider } from "src/components/custom-audio/context-provider/AudioPlaybackContext";
import SingleImageViewerProvider from "../Common/SingleImageViewer/SingleImageViewerProvider";
import CompositeEvalDialog from "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/CompositeEvalDialog";
import { MultiImageViewerProvider } from "../Common/MultiImageViewer";
import DevelopFilterBox from "./DevelopFilters/DevelopFilterBox";
import TopBanner from "./TopBanner";
import useRowViewUrl from "./DatapointDrawerV2/useRowViewUrl";
import useWavesurferCache from "src/hooks/use-wavesurfer-cache";
import AddRowData from "./AddRowData";
import DatasetLoader from "../../develop/loaders/DatasetLoader";
import { useEditSyntheticDataStore } from "src/sections/develop/AddRowDrawer/EditSyntheticData/state";
import RunningSkeletonRenderer from "src/sections/common/DevelopCellRenderer/CellRenderers/RunningSkeletonRenderer";
import { APP_CONSTANTS } from "src/utils/constants";
import { OutputTypes } from "../../common/DevelopCellRenderer/CellRenderers/cellRendererHelper";
import {
  POLL_BASE_INTERVAL_MS,
  getPollIntervalMs,
  syncAndCheckRefresh,
} from "./runningColumnStatus";
import { useAuthContext } from "src/auth/hooks";
import { READ_ONLY_ROLES } from "src/utils/rolePermissionMapping";
import { enqueueSnackbar } from "notistack";
import { useChangeSetStore } from "./Versions/changeSetStore";
import { pendingRowFromOp, pendingRowsOf } from "./Versions/pendingRows";
import { repaintForOps } from "./Versions/pendingRepaint";
import {
  invalidateDatasetSplits,
  useDatasetSplits,
} from "src/api/develop/dataset-splits";
import { isSurfaceShown } from "src/launch/launchSwitch";
import {
  clearDataGridFilters,
  clearNonSnapshotFilters,
  getDataGridView,
  useDataGridUrlSync,
  useDataGridView,
  useDataGridViewStore,
} from "./DataGrid/useDataGridView";
import {
  describeShownRows,
  gridSort,
  shownRowsQuery,
  sortFor,
} from "./DataGrid/shownRows";
import { flashRows, takeReveal } from "./DataGrid/newRowsReveal";
import { ADD_COLUMN_COL_ID, addColumnDef } from "./DataGrid/AddColumnHeader";
import {
  rowHeightFor,
  showSplitMembership,
  syncGridRowDensity,
} from "./DataGrid/dataGridView";
import useDataGridLayout from "./DataGrid/useDataGridLayout";
import useAgColumnShaping from "src/sections/common/ux/oneview/useAgColumnShaping";
import { hoverSelectClass } from "src/sections/common/ux/oneview/useHoverSelection";
import {
  RowNumberCell,
  SourceCell,
  SplitsCell,
  UpdatedCell,
  useSourceTraceStore,
} from "./DataGrid/SystemCells";
import SystemFilterPills from "./DataGrid/SystemFilterPills";
import SameOnEveryRowLine from "src/sections/common/Preview/SameOnEveryRowLine";
import { buildCellContextMenu } from "./DataGrid/gridContextMenu";
import { copyGridText } from "./DataGrid/copyGridText";
import { addColumnFilter } from "./DataGrid/gridFilterActions";
import ManageSplitsDialog from "./Splits/ManageSplitsDialog";
import { useManageSplitsStore } from "./Splits/splitStores";
import AddToQueueDialog from "src/sections/annotations/queues/components/add-to-queue-dialog";
// Versions seam (L3, PRODUCT-SPEC §3.5): as-of reads, read-only columns,
// change markers and pending cell edits.
import useAsOfGrid from "./Versions/useAsOfGrid";
import { useAsOfVersion } from "src/api/develop/dataset-versions";
import { suppressGridTyping } from "src/sections/common/ux/gridKeys"; // R4-F frozen line
import { suppressTabAtGridEnd } from "src/sections/common/ux/gridTabEnd";
import { pinnedEdgeSx } from "./DataGrid/pinnedEdge";
import { gridEndClearOfSelectionBarSx } from "./DataGrid/FloatingSelectionBar";
import { versionedCellEdit } from "./Versions/versionedCellEdit";
import {
  handleDatasetCellKeyDown,
  opensMediaEditor,
  opensTextSheet,
} from "./DoubleClickEditCell/mediaEditorRoute";
import { whenIdle } from "./whenIdle";
import {
  versionCellClassRules,
  versionCellTooltip,
  versionRowClassRules,
  useAsOfViewStore,
  useSavedRowsShown,
} from "./Versions/versionedSource";
const PdfPreviewDrawer = lazy(() => import("src/components/PdfPreviewDrawer"));
const TraceDetailDrawerV2 = lazy(
  () => import("src/components/traceDetail/TraceDetailDrawerV2"),
);

const getResultColumnConfig = (result) => result?.column_config ?? [];
const getResultIsProcessingData = (result) =>
  Boolean(result?.is_processing_data || result?.isProcessingData);
// The server says how many rows there will be only while more are on their way.
const hasRowsToCome = (result) => result?.metadata?.expected_rows != null;
const getResultIsSyntheticDataset = (result) =>
  Boolean(result?.synthetic_dataset ?? result?.syntheticDataset);
const getResultSyntheticPercentage = (result) =>
  result?.synthetic_dataset_percentage ??
  result?.syntheticDatasetPercentage ??
  100;
const getResultIsSyntheticRegenerate = (result) =>
  Boolean(result?.synthetic_regenerate);
const getResultSyntheticStatus = (result) =>
  result?.synthetic_dataset_status ??
  result?.dataset_config?.synthetic_generation_status ??
  null;
const getResultIsSyntheticGenerating = (result) => {
  if (!getResultIsSyntheticDataset(result)) return false;
  if (getResultSyntheticStatus(result) === "failed") return false;
  return getResultSyntheticPercentage(result) < 100;
};
const getResultSyntheticError = (result) =>
  result?.synthetic_dataset_error ??
  result?.dataset_config?.synthetic_generation_error ??
  null;
const getRowId = (row) => row?.row_id ?? row?.rowId;
const getColumnSourceId = (column) =>
  column?.source_id !== undefined ? column.source_id : column?.sourceId;
const getColumnOriginType = (column) =>
  column?.origin_type !== undefined ? column.origin_type : column?.originType;

const getColumnIsFrozen = (column) =>
  column?.is_frozen !== undefined ? column.is_frozen : column?.isFrozen;
const getColumnIsVisible = (column) =>
  column?.is_visible !== undefined ? column.is_visible : column?.isVisible;
const SkeletonHeader = () => {
  return <Skeleton width="60%" />;
};

const readSelectionHeaderState = (api) => {
  const state = api?.getServerSideSelectionState?.() ?? {};
  const selectAll = Boolean(state.selectAll);
  const toggledNodes = Array.isArray(state.toggledNodes)
    ? state.toggledNodes
    : [];
  const context = api?.getGridOption?.("context");
  const totalRowCount =
    context?.totalRowCount ?? context?.filteredRowCount ?? 0;
  const allSelected =
    totalRowCount > 0 &&
    ((selectAll && toggledNodes.length === 0) ||
      (!selectAll && toggledNodes.length >= totalRowCount));
  const someSelected = !allSelected && totalRowCount > 0 && toggledNodes.length > 0;
  return { allSelected, someSelected, totalRowCount };
};

export const SelectionHeader = (props) => {
  const api = props.api;
  const [selection, setSelection] = useState(() =>
    readSelectionHeaderState(api),
  );
  const storeSelectAll = useDevelopSelectedRowsStore((s) => s.selectAll);
  const storeToggledCount = useDevelopSelectedRowsStore(
    (s) => s.toggledNodes.length,
  );

  const sync = useCallback(() => {
    setSelection(readSelectionHeaderState(api));
  }, [api]);

  useEffect(() => {
    sync();
  }, [sync, storeSelectAll, storeToggledCount]);

  useEffect(() => {
    if (!api?.addEventListener) return undefined;
    const onChanged = () => sync();
    api.addEventListener("selectionChanged", onChanged);
    api.addEventListener("modelUpdated", onChanged);
    return () => {
      if (!api.isDestroyed?.()) {
        api.removeEventListener?.("selectionChanged", onChanged);
        api.removeEventListener?.("modelUpdated", onChanged);
      }
    };
  }, [api, sync]);

  const onCheckboxChange = (e) => {
    logger.debug("onCheckboxClick", e);
    e.stopPropagation(); // Stop event from reaching the header
    const { allSelected, totalRowCount } = readSelectionHeaderState(api);
    if (allSelected) {
      api.setServerSideSelectionState({ selectAll: false, toggledNodes: [] });
    } else if (totalRowCount > 0) {
      api.setServerSideSelectionState({ selectAll: true, toggledNodes: [] });
    }
    sync();
  };

  return (
    <Box
      onClick={(e) => e.stopPropagation()}
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        width: "100%",
        height: "100%",
      }}
    >
      <Checkbox
        size="small"
        disabled={selection.totalRowCount === 0}
        checked={selection.allSelected}
        indeterminate={selection.someSelected}
        onChange={onCheckboxChange}
        inputProps={{
          "aria-label": selection.allSelected
            ? "Deselect all rows"
            : "Select all rows",
        }}
        sx={{
          p: 0.5,
          "& svg": { pointerEvents: "none" },
          "& input": { zIndex: 2 },
        }}
      />
    </Box>
  );
};

SelectionHeader.propTypes = {
  api: PropTypes.shape({
    getServerSideSelectionState: PropTypes.func.isRequired,
    setServerSideSelectionState: PropTypes.func.isRequired,
    getGridOption: PropTypes.func,
    addEventListener: PropTypes.func,
    removeEventListener: PropTypes.func,
    isDestroyed: PropTypes.func,
  }).isRequired,
};

// SelectionHeader draws this grid's select-all checkbox. Without `false` the
// Community grid adds its own beside any header a grid brings: two checkboxes.
const ROW_SELECTION = { mode: "multiRow", headerCheckbox: false };

const selectionColumnDef = {
  pinned: "left",
  lockPinned: true,
  headerComponent: SelectionHeader,
};

// Scenario grids (not versioned) keep the dataset-wide column config; the
// one-view layout shapes only the dataset page's grid.
const NO_GRID = { current: null };

/** The one-view layout owns visibility and freeze (A1-10). */
const withoutLayoutKeys = (def) => {
  // eslint-disable-next-line no-unused-vars
  const { hide, pinned, ...rest } = def;
  return def.children
    ? { ...rest, children: def.children.map(withoutLayoutKeys) }
    : rest;
};

const CustomRowOverlay = ({
  failedToGenerateData,
  syntheticGenerationError,
  setOpenSummaryDrawer,
  gridApiRef,
  updateProcessingSyntheticData,
  failureReason,
}) => {
  const { dataset } = useParams();
  const { data: tableData } = useQuery(
    getDatasetQueryOptions(dataset, 0, [], [], "", { enabled: false }),
  );

  const result = tableData?.data?.result;
  const resolvedError =
    syntheticGenerationError || getResultSyntheticError(result);
  const getStatus = () => {
    if (
      failedToGenerateData ||
      getResultSyntheticStatus(result) === "failed" ||
      Boolean(resolvedError)
    ) {
      return "failed-to-generate-synthetic";
    }
    if (getResultIsSyntheticRegenerate(result)) return "regenerating-synthetic";
    return "default-synthetic";
  };

  return (
    <Box
      sx={{
        position: "absolute",
        top: 40,
        left: 0,
        right: 0,
        bottom: 0,
        backgroundColor: "background.paper",
        zIndex: 9999,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        width: "100%",
        height: "100%",
      }}
    >
      {DatasetLoader({
        status: getStatus(),
        errorMessage: resolvedError,
        onAction: () => setOpenSummaryDrawer(true),
        gridApiRef,
        isSyntheticDataset: getResultIsSyntheticDataset(result),
        updateProcessingSyntheticData,
        failureReason,
      })}
    </Box>
  );
};

CustomRowOverlay.propTypes = {
  failedToGenerateData: PropTypes.bool,
  syntheticGenerationError: PropTypes.string,
  setOpenSummaryDrawer: PropTypes.func,
  gridApiRef: PropTypes.object,
  updateProcessingSyntheticData: PropTypes.func,
  failureReason: PropTypes.string,
};

// The URL parameters that narrow the grid.
const FILTER_PARAMS = ["expr", "filters", "q", "failed", "splits", "fevals"];

/** Pending new rows (change-set `add_row`) as table rows with a `New` chip. */
const pendingNewRows = (datasetId) =>
  pendingRowsOf(useChangeSetStore.getState().getOps(datasetId));

// Reads a cancelled block may repeat before it is left to the next refresh.
const MAX_CANCELLED_READS = 3;
// Max immediate re-reads when a cell write commits while a read is in flight.
const MAX_WRITE_RACE_READS = 2;

// Resolving a saved view's deleted splits can clear `waiting` without
// changing the request or causing another block read.
const requestedRowsKey = ({ view, filters, search, sort }) =>
  JSON.stringify([view, filters, search, sort]);

export const getDataSource = (
  queryClient,
  datasetId,
  setFailedToGenerateData,
  updateRefreshing,
  updateProcessingSyntheticData,
  overlayTimeoutRef,
  versioned = false,
  onReadError = () => {},
  setFailureReason = () => {},
  onTotalRows = () => {},
  isPollingRun = () => false,
  onPageResultLoaded = () => {},
) => {
  let active = true;
  let destroyed = false;
  let gridApi;
  let lastWriteVersion = getCellWriteDatasetVersion(datasetId);
  let staleReadVersion = null;
  let staleReadShownKey = null;
  let lastExhaustedRefreshVersion = null;
  let deferredDrainRefresh = false;
  let editingStoppedBoundApi = null;

  const isEditingAnyCell = (api) => (api?.getEditingCells?.()?.length ?? 0) > 0;

  const clearEditingStoppedListener = () => {
    if (editingStoppedBoundApi && !editingStoppedBoundApi.isDestroyed?.()) {
      editingStoppedBoundApi.removeEventListener?.(
        "cellEditingStopped",
        onEditingStopped,
      );
    }
    editingStoppedBoundApi = null;
  };

  const triggerDrainRefreshIfReady = () => {
    if (!active) return;
    const currentVersion = getCellWriteDatasetVersion(datasetId);
    if (currentVersion !== lastWriteVersion) {
      lastWriteVersion = currentVersion;
      queryClient?.invalidateQueries?.({
        queryKey: ["dataset-detail", datasetId],
        refetchType: "none",
      });
    }
    if (staleReadVersion === null) return;
    const status = getCellWriteQueueStatus(datasetId);
    if (status.pendingCount > 0) return;
    if (currentVersion === staleReadVersion) return;
    const api = gridApi;
    if (!api || api.isDestroyed?.()) {
      staleReadVersion = null;
      staleReadShownKey = null;
      deferredDrainRefresh = false;
      clearEditingStoppedListener();
      return;
    }
    if (isEditingAnyCell(api)) {
      deferredDrainRefresh = true;
      if (editingStoppedBoundApi !== api && api.addEventListener) {
        clearEditingStoppedListener();
        editingStoppedBoundApi = api;
        api.addEventListener("cellEditingStopped", onEditingStopped);
      }
      return;
    }
    staleReadVersion = null;
    staleReadShownKey = null;
    deferredDrainRefresh = false;
    clearEditingStoppedListener();
    api.refreshServerSide?.({ purge: false });
  };

  function onEditingStopped() {
    if (!deferredDrainRefresh) {
      clearEditingStoppedListener();
      return;
    }
    // Wait one microtask so Tab navigation into the next cell's editor is
    // visible before deciding whether editing has ended.
    Promise.resolve().then(() => {
      if (!active || !deferredDrainRefresh) return;
      triggerDrainRefreshIfReady();
    });
  }

  const unsubscribe = versioned
    ? queryClient.getQueryCache().subscribe((event) => {
        if (
          event.type === "updated" &&
          event.action.type === "success" &&
          JSON.stringify(event.query.queryKey) ===
            JSON.stringify(commentGridKey(datasetId))
        )
          gridApi?.refreshServerSide({ purge: true });
      })
    : () => {};
  const unsubscribeWrites = subscribeCellWriteQueue(triggerDrainRefreshIfReady);
  const source = {
    destroy: () => {
      if (destroyed) return;
      destroyed = true;
      active = false;
      staleReadVersion = null;
      staleReadShownKey = null;
      lastExhaustedRefreshVersion = null;
      deferredDrainRefresh = false;
      clearEditingStoppedListener();
      unsubscribe();
      unsubscribeWrites();
    },
    getRows: async (params, cancelledReads = 0, writeRaceRetries = 0) => {
      gridApi = params.api;
      const { request } = params;
      const pageNumber = Math.max(
        0,
        Math.floor(request.startRow / DATASET_ROWS_LIMIT),
      );
      // Only the dataset page reads past versions; scenario grids stay on latest.
      const shown = describeShownRows(datasetId, {
        versioned,
        sort: sortFor(request.sortModel),
      });
      const isLiveRead = !shown.view;
      const pageOptions = {
        enabled: true,
        staleTime: 5 * 1000,
        pageSize: DATASET_ROWS_LIMIT,
      };
      let tempOrigin;

      if (overlayTimeoutRef.current) {
        clearTimeout(overlayTimeoutRef.current);
        overlayTimeoutRef.current = null;
      }

      try {
        const queryOptions = shownRowsQuery(
          queryClient,
          shown,
          pageNumber,
          pageOptions,
        );
        const writesBefore = isLiveRead
          ? getCellWriteQueueStatus(datasetId)
          : null;
        const versionBefore = isLiveRead
          ? getCellWriteDatasetVersion(datasetId)
          : 0;
        const cachedState = queryClient.getQueryState(queryOptions.queryKey);
        const servedFromCache =
          writeRaceRetries === 0 &&
          cachedState?.data !== undefined &&
          !cachedState.isInvalidated;
        const headerKey = getDatasetQueryKey(datasetId, 0, [], [], "");
        const before = queryClient.getQueryState(headerKey);
        const data = servedFromCache
          ? cachedState.data
          : await queryClient.fetchQuery({
              ...queryOptions,
              ...(writeRaceRetries > 0 ? { staleTime: 0 } : {}),
              meta: { ...queryOptions.meta, errorHandled: true },
            });
        if (!active) return;

        let hasUnsavedLiveWrites = false;
        let schedulePostExhaustRefresh = false;
        if (isLiveRead) {
          const writesAfter = getCellWriteQueueStatus(datasetId);
          const versionAfter = getCellWriteDatasetVersion(datasetId);
          const writeCompletedDuringRead = versionAfter !== versionBefore;
          hasUnsavedLiveWrites =
            writesAfter.pendingCount > 0 || writesAfter.failedCount > 0;
          const racedWithWrites =
            writeCompletedDuringRead ||
            writesBefore.pendingCount > 0 ||
            writesBefore.failedCount > 0 ||
            hasUnsavedLiveWrites;

          if (racedWithWrites) {
            queryClient?.invalidateQueries?.({
              queryKey: queryOptions.queryKey,
              exact: true,
              refetchType: "none",
            });
          }

          if (writeCompletedDuringRead && writesAfter.pendingCount === 0) {
            if (writeRaceRetries < MAX_WRITE_RACE_READS) {
              return source.getRows(
                params,
                cancelledReads,
                writeRaceRetries + 1,
              );
            }
            if (lastExhaustedRefreshVersion !== versionAfter) {
              lastExhaustedRefreshVersion = versionAfter;
              staleReadVersion =
                staleReadShownKey === shown.key && staleReadVersion !== null
                  ? Math.min(staleReadVersion, versionBefore)
                  : versionBefore;
              staleReadShownKey = shown.key;
              schedulePostExhaustRefresh = true;
            }
          } else if (hasUnsavedLiveWrites) {
            staleReadVersion =
              staleReadShownKey === shown.key && staleReadVersion !== null
                ? Math.min(staleReadVersion, versionBefore)
                : versionBefore;
            staleReadShownKey = shown.key;
          } else if (staleReadShownKey !== shown.key) {
            staleReadVersion = null;
            staleReadShownKey = null;
          }
        }
        const result = data?.data?.result;
        const processingData = getResultIsProcessingData(result);
        // Capture the old polling mode before this read updates upload state.
        const wasPollingRun = isLiveRead && isPollingRun();

        useProcessingStore.getState().setIsProcessingData(processingData);

        const rows = processingData ? DUMMY_ROWS : result?.table ?? [];

        const totalRows = processingData
          ? DUMMY_ROWS.length
          : result?.metadata?.total_rows ?? 0;
        if (!processingData) {
          onTotalRows(totalRows);
        }

        tempOrigin = getResultIsSyntheticDataset(result)
          ? DATASET_TYPES["SYNTHETIC_DATASET"]
          : null;
        const columnConfig = getResultColumnConfig(result);

        const isSynthetic = getResultIsSyntheticDataset(result);
        const syntheticStatus = isSynthetic
          ? getResultSyntheticStatus(result)
          : null;
        const syntheticFailed = syntheticStatus === "failed";
        const syntheticError = isSynthetic
          ? getResultSyntheticError(result)
          : null;

        if (isSynthetic) {
          const syntheticPercentage = getResultSyntheticPercentage(result);
          params.api.syntheticDatasetPercentage = syntheticPercentage;
          if (syntheticFailed) {
            setFailedToGenerateData(true);
            useEditSyntheticDataStore
              .getState()
              .setSyntheticGenerationError(syntheticError);
            updateProcessingSyntheticData(false);
          } else {
            setFailedToGenerateData(false);
            useEditSyntheticDataStore
              .getState()
              .setSyntheticGenerationError(null);
            updateProcessingSyntheticData(syntheticPercentage !== 100);
          }
        }
        onPageResultLoaded();

        // If the backend recorded a failure reason, flip the UI into the
        // failed state and store the reason so DatasetLoader can display it.
        if (data?.data?.result?.failure_reason) {
          setFailedToGenerateData(true);
          setFailureReason(data.data.result.failure_reason);
          // The rows themselves are valid (HTTP 200), so the success() below
          // clears the loading overlay and the failure screen would never be
          // visible. Re-show it once the load settles so the reason persists.
          if (overlayTimeoutRef.current) {
            clearTimeout(overlayTimeoutRef.current);
            overlayTimeoutRef.current = null;
          }
          overlayTimeoutRef.current = setTimeout(() => {
            params.api.showLoadingOverlay();
          }, 100);
        } else if (isSynthetic && !syntheticFailed) {
          setFailedToGenerateData(false);
          setFailureReason(null);
        }

        // IT-R2 G5 P4: a `system:row_ids` view (e.g. `New (6)` after an
        // import) narrows the pending rows too.
        const onlyIds = versioned ? getDataGridView(datasetId).rowIds : [];
        const pendingRows = (
          versioned && !processingData ? pendingNewRows(datasetId) : []
        ).filter((r) => !onlyIds?.length || onlyIds.includes(getRowId(r)));
        const generating =
          isSynthetic &&
          (syntheticFailed || getResultSyntheticPercentage(result) !== 100);
        // A late answer for an earlier view must not replace this view's
        // count. `shownKey` says which rows the count is of; placeholder rows
        // stand for none, so "all rows" actions wait.
        const now = describeShownRows(datasetId, {
          versioned,
          sort: gridSort(params.api),
        });
        const sameRequest =
          now.key === shown.key ||
          requestedRowsKey(now) === requestedRowsKey(shown);
        // A saved version cannot start or stop a live run.
        if (isLiveRead && sameRequest) {
          updateRefreshing(
            !syntheticFailed &&
              (processingData ||
                syncAndCheckRefresh(
                  queryClient,
                  headerKey,
                  before,
                  columnConfig,
                  servedFromCache || cachedState?.fetchStatus === "fetching",
                  wasPollingRun,
                )),
            hasRowsToCome(result),
            wasPollingRun,
          );
        }
        // When no split survived, this is also the resolved view's count.
        if (now.key === shown.key || (sameRequest && !now.waiting)) {
          params.api.setGridOption("context", {
            totalRowCount: (totalRows ?? 0) + pendingRows.length,
            filteredRowCount: totalRows ?? 0,
            datasetId,
            shownKey: processingData || generating ? null : now.key,
          });
        }

        if (generating) {
          params.success({
            rowData: [],
            rowCount: 0,
          });
          if (overlayTimeoutRef.current) {
            clearTimeout(overlayTimeoutRef.current);
            overlayTimeoutRef.current = null;
          }

          overlayTimeoutRef.current = setTimeout(() => {
            params.api.showLoadingOverlay();
          }, 100);
        } else {
          if (getResultIsSyntheticDataset(result)) {
            updateProcessingSyntheticData(false);
          }
          const rawRows = rows || [];
          const fetchedRows =
            isLiveRead && !processingData
              ? applyPendingCellWrites(datasetId, rawRows, {
                  sinceVersion: versionBefore,
                })
              : rawRows;
          const isLastPage = fetchedRows.length < DATASET_ROWS_LIMIT;

          // Pending new rows trail the last block, so server blocks keep
          // their 30-row boundaries; rowCount includes them.
          const atEnd =
            request.startRow + fetchedRows.length >= (totalRows ?? 0);
          params.success({
            rowData:
              atEnd && pendingRows.length
                ? [...fetchedRows, ...pendingRows]
                : fetchedRows,
            rowCount: totalRows + pendingRows.length,
          });
          if (schedulePostExhaustRefresh) {
            Promise.resolve().then(() => {
              triggerDrainRefreshIfReady();
            });
          }
          // IT-R2 G5 P4: the rows an import just added are scrolled to and
          // flashed once.
          if (versioned && atEnd && pendingRows.length) {
            const reveal = takeReveal(datasetId);
            if (reveal) setTimeout(() => flashRows(params.api, reveal), 150);
          }

          // Prefetch the next two pages so scrolling stays ahead of the
          // network and never shows the 2-3s block loader. Pages past the
          // end of the dataset are skipped — e.g. on the second-to-last
          // page only the last page is prefetched, not a non-existent one.
          // A prefetched page is reused only while it is still fresh when
          // getRows consumes it — that is why this and the fetchQuery
          // above use staleTime 5s; with staleTime 0 the page is stale on
          // arrival and getRows fetches it again, wasting the prefetch.
          // perf #6: the first page renders alone; the next pages load when
          // the browser is idle (one page ahead on the first load, two
          // while scrolling), never in the first page's critical path.
          if (!isLastPage && !hasUnsavedLiveWrites) {
            const totalPages = totalRows
              ? Math.ceil(totalRows / DATASET_ROWS_LIMIT)
              : pageNumber + 1;
            const ahead =
              pageNumber === 0
                ? [pageNumber + 1]
                : [pageNumber + 1, pageNumber + 2];
            whenIdle(() => {
              if (!active) return;
              if (isLiveRead) {
                const currentWrites = getCellWriteQueueStatus(datasetId);
                if (
                  currentWrites.pendingCount > 0 ||
                  currentWrites.failedCount > 0
                ) {
                  return;
                }
              }
              ahead
                .filter((page) => page < totalPages)
                .forEach((page) => {
                  queryClient.prefetchQuery(
                    shownRowsQuery(queryClient, shown, page, pageOptions),
                  );
                });
            });
          }
        }
      } catch (e) {
        // Flow-control errors from request cancellation are not real failures:
        //   • React Query throws CancelledError when a new query supersedes an
        //     in-flight one (common during bulk stop-eval / invalidations).
        //     Its class extends Error but never sets `this.name`, and the
        //     constructor name gets mangled in production — only `instanceof`
        //     (via `isCancelledError`) is reliable.
        //   • Axios throws CanceledError (one L) / code ERR_CANCELED when the
        //     underlying request is aborted before React Query wraps it.
        //   • Fetch / AbortController surfaces AbortError.
        // Don't log or flip the grid into failed state for any of these.
        const err = e;
        const name = err?.name;
        const isCancelled =
          isCancelledError(err) ||
          name === "CanceledError" ||
          name === "AbortError" ||
          err?.code === "ERR_CANCELED";
        if (!active) return;
        if (isCancelled) {
          // A refetch (a save's or a rename's invalidation) cancelled this
          // read. Dropping it leaves the block showing its old rows, so read
          // again, which takes the refetch's fresh page.
          if (cancelledReads < MAX_CANCELLED_READS)
            return source.getRows(params, cancelledReads + 1, writeRaceRetries);
          return;
        }
        // A refusal can arrive after the filter, search, sort or version it was
        // for is gone: the rows asked for since then stay on the page.
        const now = describeShownRows(datasetId, {
          versioned,
          sort: gridSort(params.api),
        });
        if (requestedRowsKey(now) === requestedRowsKey(shown)) {
          onReadError({ datasetId, error: e });
        }
        logger.error("[getRows] failed", {
          message: e instanceof Error ? e.message : String(e),
          stack: e instanceof Error ? e.stack : undefined,
        });
        params.fail();
        if (tempOrigin === DATASET_TYPES["SYNTHETIC_DATASET"]) {
          setFailedToGenerateData(true);
          overlayTimeoutRef.current = setTimeout(() => {
            params.api.showLoadingOverlay();
          }, 100);
        }
      }
    },
  };
  return source;
};

const onRowSelectionChanged = ({ api, context, source }) => {
  if (!isGridApiLive(api)) return;
  logger.debug("onRowSelectionChanged", { api, context, source });
  const totalRowCount = context?.totalRowCount;
  const { selectAll, toggledNodes } = api.getServerSideSelectionState();

  if (selectAll && totalRowCount - toggledNodes.length === 0) {
    // Every row is unticked: nothing is selected, not "all but these".
    api.deselectAll();
    useDevelopSelectedRowsStore.setState({
      toggledNodes: [],
      selectAll: false,
    });
    return;
  }

  useDevelopSelectedRowsStore.setState({
    toggledNodes: toggledNodes,
    selectAll: selectAll,
  });
};

const onHeaderClicked = ({ api, column, event, ..._rest }) => {
  // Check if click is from checkbox - if so, don't handle header click
  // if (event?.target?.classList?.contains("ag-selection-checkbox")) {
  //   return;
  // }
  // if (column?.colId === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN) {
  //   const { selectAll } = api.getServerSideSelectionState();
  //   if (selectAll) {
  //     api.setServerSideSelectionState({ selectAll: false, toggledNodes: [] });
  //   } else {
  //     api.setServerSideSelectionState({ selectAll: true, toggledNodes: [] });
  //   }
  // }
};

const getDefaultColDefs = () => {
  return [
    {
      headerName: "Column 1",
      field: "name",
      flex: 1,
      headerComponent: SkeletonHeader,
      cellRenderer: RunningSkeletonRenderer,
      id: 1,
    },
    {
      headerName: "Column 2",
      field: "numberOfDatapoints",
      flex: 1,
      headerComponent: SkeletonHeader,
      cellRenderer: RunningSkeletonRenderer,
      id: 2,
    },
    {
      headerName: "Column 3",
      field: "numberOfExperiments",
      flex: 1,
      headerComponent: SkeletonHeader,
      cellRenderer: RunningSkeletonRenderer,
      id: 3,
    },
    {
      headerName: "Column 4",
      field: "numberOfOptimisations",
      flex: 1,
      headerComponent: SkeletonHeader,
      cellRenderer: RunningSkeletonRenderer,
      id: 4,
    },
  ];
};

const AVERAGE_ROW_ID = "__average__";

const SystemHeader = ({ displayName }) => (
  <Box
    sx={{
      display: "flex",
      alignItems: "center",
      height: "100%",
      px: 1,
      typography: "s2",
      fontWeight: "fontWeightMedium",
      color: "text.secondary",
    }}
  >
    {displayName}
  </Box>
);
SystemHeader.propTypes = { displayName: PropTypes.string };

/**
 * Versioned grid columns (area-datasets G1, G2): `Row` pinned after the
 * checkbox, `Splits` next to it, the dataset's columns, then `Source` and
 * `Updated`. Wrap density turns on auto height for every data column.
 */
// eslint-disable-next-line react-refresh/only-export-components
export const withSystemColumns = (
  columnMap,
  { dataset, hasSplits, wrap, collab = [] },
) => {
  const params = { datasetId: dataset };
  // No `field`: these cells draw from the whole row, and AG Grid redraws a cell
  // with a field only when that field's own value changes.
  const system = (colId, headerName, extra) => ({
    colId,
    headerName,
    headerComponent: SystemHeader,
    editable: false,
    suppressHeaderMenuButton: true,
    cellRendererParams: params,
    lockPinned: true,
    ...extra,
  });
  // AG Grid measures auto-height cells from their content, so the cell
  // must not stretch to 100% of the row.
  const autoHeight = {
    autoHeight: true,
    wrapText: true,
    cellStyle: { padding: 0, display: "flex", flexDirection: "column" },
  };
  const dataCols = columnMap.map(withoutLayoutKeys).map((c) =>
    wrap
      ? {
          ...c,
          ...autoHeight,
          ...(c.children && {
            children: c.children.map((ch) => ({ ...ch, ...autoHeight })),
          }),
        }
      : c,
  );
  return [
    system("system:order", "Row", {
      width: 72,
      minWidth: 72,
      maxWidth: 72,
      pinned: "left",
      // Rows already come in this order, and get-row-data refuses it as a
      // sort, so a sorted Row column would keep the row from opening.
      sortable: false,
      resizable: false,
      cellRenderer: RowNumberCell,
      headerComponent: undefined,
    }),
    ...(hasSplits
      ? [
          system("system:splits", "Splits", {
            width: 170,
            sortable: false,
            cellRenderer: SplitsCell,
          }),
        ]
      : []),
    ...dataCols,
    system("system:source", "Source", {
      width: 160,
      sortable: false,
      cellRenderer: SourceCell,
    }),
    system("system:updated", "Updated", {
      width: 150,
      sortable: false,
      cellRenderer: UpdatedCell,
    }),
    ...collabSystemColumns(system, collab),
  ];
};

export const getAverageColumnConfig = (columns, tableRows) => {
  if (!columns?.length) {
    return [];
  }
  const grouping = {};

  const bottomRow = {};

  const firstRow = tableRows?.[0];

  for (const eachCol of columns) {
    const sourceId = getColumnSourceId(eachCol);
    const originType = getColumnOriginType(eachCol);
    if (
      sourceId &&
      (originType === "evaluation" || originType === "evaluation_reason")
    ) {
      if (!grouping[sourceId]) {
        grouping[sourceId] = [eachCol];
      } else {
        grouping[sourceId].push(eachCol);
      }
    } else {
      grouping[eachCol?.id] = [eachCol];
    }
  }

  for (const [_, cols] of Object.entries(grouping)) {
    // Ensure evaluation columns come before evaluation_reason so we
    // pick the result column (which carries average_score) as cols[0].
    if (cols.length > 1) {
      cols.sort((a, b) => {
        const aType = a.originType || a.origin_type || "";
        const bType = b.originType || b.origin_type || "";
        if (aType === "evaluation" && bType !== "evaluation") return -1;
        if (bType === "evaluation" && aType !== "evaluation") return 1;
        return 0;
      });
    }

    if (cols.length === 1) {
      const eachCol = cols[0];

      const isNumericOutput =
        firstRow?.[eachCol.id]?.value_infos?.output === OutputTypes.NUMERIC;

      bottomRow[eachCol.id] =
        eachCol?.average_score === 0 || eachCol?.average_score ? (
          isNumericOutput ? (
            `Average : ${eachCol?.average_score}`
          ) : (
            `Average : ${eachCol?.average_score}%`
          )
        ) : eachCol?.metadata?.average_cost ||
          eachCol?.metadata?.average_latency ||
          eachCol?.metadata?.average_tokens ? (
          <div
            style={{
              display: "flex",
              gap: 2,
              lineHeight: "1.5",
              alignItems: "center",
            }}
          >
            <Iconify
              icon="solar:clock-circle-linear"
              sx={{
                display: "flex",
                gap: 0.5,
                alignItems: "center",
                width: 11,
                height: 11,
                marginRight: "2px",
              }}
            />
            {eachCol?.metadata?.average_latency == null
              ? "-"
              : `${Math.round(eachCol.metadata.average_latency)}ms`}
            <SvgColor
              src="/assets/icons/components/ic_coin.svg"
              sx={{
                width: 14,
                height: 14,
                marginLeft: "16px",
                marginRight: "2px",
                color: "text.primary",
              }}
            />
            {Math.round(eachCol?.metadata?.average_tokens)}
            <Iconify
              icon="solar:dollar-minimalistic-linear"
              sx={{
                display: "flex",
                alignItems: "center",
                width: 11,
                height: 11,
                marginLeft: "16px",
                marginRight: "-2px",
              }}
            />
            {formatExactMoney(eachCol?.metadata?.average_cost, {
              prefix: "",
              minimumFractionDigits: 6,
            })}
          </div>
        ) : (
          ""
        );
    } else {
      const eachCol = cols[0];

      bottomRow[eachCol.id] =
        eachCol?.average_score === 0 || eachCol?.average_score
          ? firstRow?.[eachCol.id]?.value_infos?.output === "numeric"
            ? `Average : ${eachCol?.average_score}`
            : `Average : ${eachCol?.average_score}%`
          : "";
    }
  }

  // Skip the pinned summary row when no column has a value to show; otherwise
  // every cell is "" and AG Grid renders a blank placeholder row at the bottom.
  if (!Object.values(bottomRow).some(Boolean)) {
    return [];
  }

  return [
    {
      // AG Grid calls getRowId for pinned rows too; give it a stable id.
      row_id: AVERAGE_ROW_ID,
      checkbox: "",
      ...bottomRow,
    },
  ];
};
const DATASET_ROWS_LIMIT = 30;
const BATCH_SIZE = 3;
// The grid only warms the saved-evals cache: fetch without polling and
// without re-rendering this component when the result changes.
const EVALS_LIST_WARMUP_OPTIONS = {
  refetchInterval: false,
  notifyOnChangeProps: [],
};
// Versioned grid: 52 px two-line headers (name, then role / stats).
const VERSIONED_THEME = { columnBorder: true, headerHeight: "52px" };
const VERSIONED_GRID_CONTAINER = { flex: "1 1 0", minHeight: 0 };

function buildPollFingerprint(result, columnConfig, processingData) {
  const cols = Array.isArray(columnConfig)
    ? columnConfig.map((c) => `${c?.id ?? ""}:${c?.status ?? ""}`).join(",")
    : "";
  const table = Array.isArray(result?.table)
    ? result.table
        .map((row) => {
          const rowId = row?.row_id ?? "";
          const cellParts = Object.entries(row || {})
            .filter(
              ([k]) => k !== "row_id" && k !== "order" && k !== "row_meta",
            )
            .map(([k, v]) => {
              if (!v || typeof v !== "object") return `${k}:${String(v ?? "")}`;
              return `${k}:${v.status ?? ""}:${String(v.cell_value ?? "")}`;
            })
            .join("|");
          return `${rowId}=[${cellParts}]`;
        })
        .join(";")
    : "";
  const pct = getResultIsSyntheticDataset(result)
    ? getResultSyntheticPercentage(result)
    : "";
  const total = result?.metadata?.total_rows ?? "";
  const counts = JSON.stringify(result?.metadata?.counts ?? null);
  return `${processingData ? 1 : 0}|${pct}|${total}|${counts}|${cols}|${table}`;
}

const DevelopDataV2 = ({
  datasetId,
  viewOptions,
  versioned: versionedProp,
}) => {
  const { role } = useAuthContext();
  const roleViewer = READ_ONLY_ROLES.includes(role);
  const gridApiRef = useRef(null);
  const agTheme = useAgThemeWith(
    versionedProp ?? !datasetId ? VERSIONED_THEME : AG_THEME_OVERRIDES.dataGrid,
  );
  const queryClient = useQueryClient();
  const { dataset: datasetFromParams } = useParams();
  const _viewOptions = getDatasetViewOptions(viewOptions);

  const dataset = datasetId || datasetFromParams;
  // v2.1 g8 (access:gates): a member whose access to this dataset is View
  // gets the viewer grid (no cell edit, no column menu writes, no `+`
  // column), whatever their workspace role. The server's guard refuses too.
  const access = resolveDevelopDatasetAccess(
    useDatasetAccess(dataset),
    Boolean(endpoints?.develop?.datasetAccess),
  );
  const isViewerRole = gridViewOnly({ roleViewer, can: access.can });
  // R7: the dataset page's grid is versioned (row numbers, splits, header
  // stats, pending edits). Scenario grids pass `datasetId` and stay classic.
  const versioned = versionedProp ?? !datasetId;
  const showSummary = useShowSummaryStoreShallow((s) => s.showSummary);
  const { rowId: openRowId, openRow } = useRowViewUrl();
  const gridView = useDataGridView(dataset);
  // One view (A1-10): the server config lists the columns; this user's
  // layout shows / hides / freezes / orders them (the toolbar's View menu
  // and the header menu edit the same layout).
  const layout = useDataGridLayout(dataset, {
    commands: false,
    enabled: versioned,
  });
  const shaping = useAgColumnShaping({
    gridRef: versioned ? gridApiRef : NO_GRID,
    layout,
  });
  const layoutRef = useRef(layout);
  layoutRef.current = layout;
  // HO D4: the optional Row info columns the catalog offers.
  const collabColumnIds = useMemo(
    () =>
      (layout?.catalog ?? [])
        .map((c) => c.id)
        .filter((id) => COLLAB_COLUMN_IDS.includes(id)),
    [layout?.catalog],
  );
  const hasSelection = useDevelopSelectedRowsStore(
    (s) => s.selectAll || s.toggledNodes.length > 0,
  );
  const { data: splitData } = useDatasetSplits(dataset, {
    enabled:
      versioned &&
      isSurfaceShown("dataset.splits") &&
      isDevelopEndpointOffered(endpoints?.develop?.splits?.list),
  });
  useDataGridUrlSync(dataset, splitData?.splits, { enabled: versioned });
  const sourceTrace = useSourceTraceStore((s) => s.trace);
  const closeSourceTrace = useSourceTraceStore((s) => s.close);
  const setManageSplitsOpen = useManageSplitsStore((s) => s.setOpen);
  const [queueTarget, setQueueTarget] = useState(null);
  // W4 §9 (M6): the cell menu's Assign row to… and Comment on row.
  const [assignRowId, setAssignRowId] = useState(null);
  const [searchParams, setSearchParams] = useSearchParams();
  // v2.1 g8 (create:from-production, header:more): `add=production` (the
  // header's Add production failures, a shared link) opens the production
  // sheet on this dataset, then leaves the URL. Viewers get the refusal.
  const addParam = searchParams.get("add");
  useEffect(() => {
    const act = addParamAction({
      addParam,
      datasetId: dataset,
      can: access.can,
      roleViewer,
      loading: access.isLoading,
    });
    if (!act || act.kind === "wait") return;
    const next = new URLSearchParams(window.location.search);
    next.delete("add");
    setSearchParams(next, { replace: true });
    if (act.kind === "refuse") {
      enqueueSnackbar(
        access.reason("edit") || "You can't add rows to this dataset.",
        { variant: "info" },
      );
      return;
    }
    openAddData(act.request);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [addParam, dataset, access.isLoading]);
  const canAssign = !isViewerRole && access.can.edit;
  const accessReason = access.reason;
  const lastPointer = useRef({ x: 0, y: 0 });
  const rowOpenTimer = useRef(null);
  const lastCellClick = useRef({ key: null, at: 0 });
  const pointerDownAt = useRef(0);
  const editingGuardRef = useRef({ active: false, stoppedAt: 0 });
  const openRowRef = useRef(openRowId);
  openRowRef.current = openRowId;
  const focusFollowTimer = useRef(null);

  // Warm the saved-evals list cache for this dataset so per-cell renderers
  // (CustomCellRender) and the datapoint drawer can synchronously look up
  // the eval_type for an eval column. This is the same query key the
  // EvaluationDrawer uses, so the request is deduped. The warm-up fetches
  // once (and again on window focus or invalidation), does not poll, and does
  // not re-render the grid, because cells read the cache synchronously. An
  // open drawer keeps its own 5s polling on the same query.
  useEvalsList(
    _viewOptions.showEvals ? dataset : undefined,
    { eval_type: "user" },
    "dataset",
    undefined,
    EVALS_LIST_WARMUP_OPTIONS,
  );
  const isRefreshingColumns = useRef(false);
  const unchangedPollTicksRef = useRef(0);
  const lastPollFingerprintsRef = useRef(new Map());
  const polls = useRef({ issued: 0, accepted: 0 });
  const supersedePolls = useCallback(() => {
    polls.current.accepted = ++polls.current.issued;
    unchangedPollTicksRef.current = 0;
    lastPollFingerprintsRef.current.clear();
  }, []);
  const areRowsComing = useRef(false);
  const { setGridApi, setRefetchTable } = useDevelopDetailContext();
  const setEditCell = useEditCellStoreShallow((s) => s.setEditCell);
  const performedClicks = useRef(0);
  const clickTimeout = useRef(null);
  const isProcessingSyntheticData = useRef(false);
  const [isSyntheticProcessing, setIsSyntheticProcessing] = useState(false);
  const [hasLoadedPageResult, setHasLoadedPageResult] = useState(false);
  const isStoreProcessingData = useProcessingStore((s) => s.isProcessingData);
  const { processingComplete, setProcessingComplete } = useDatasetOriginStore();
  const overlayTimeoutRef = useRef(null);
  const wasProcessingData = useRef(false);

  const handlePageResultLoaded = useCallback(() => {
    setHasLoadedPageResult(true);
  }, []);

  useEffect(() => {
    isProcessingSyntheticData.current = false;
    setIsSyntheticProcessing(false);
    setHasLoadedPageResult(false);
    useProcessingStore.getState().setIsProcessingData(false);
  }, [dataset]);

  const updateProcessingSyntheticData = useCallback(
    (val) => {
      logger.debug({ isProcessingSyntheticData: val });
      isProcessingSyntheticData.current = val;
      setIsSyntheticProcessing(Boolean(val));

      setProcessingComplete(!val);
    },
    [setProcessingComplete],
  );

  const isPollingRun = useCallback(
    () =>
      isRefreshingColumns.current &&
      !areRowsComing.current &&
      !useProcessingStore.getState().isProcessingData &&
      !isProcessingSyntheticData.current,
    [],
  );

  const updateRefreshing = useCallback(
    (val, rowsComing, wasPollingRun) => {
      if (wasPollingRun && !val && !rowsComing) {
        // A block saw completion before the next poll. Retire pending polls
        // and refresh the other visible blocks after this one calls success.
        supersedePolls();
        const generation = polls.current.accepted;
        const api = gridApiRef.current?.api;
        Promise.resolve().then(() => {
          if (
            polls.current.accepted === generation &&
            gridApiRef.current?.api === api &&
            isGridApiLive(api)
          ) {
            api.refreshServerSide({ purge: false });
          }
        });
      }
      isRefreshingColumns.current = val || rowsComing;
      areRowsComing.current = rowsComing;
      if (!isRefreshingColumns.current) {
        unchangedPollTicksRef.current = 0;
        lastPollFingerprintsRef.current.clear();
      }
    },
    [supersedePolls],
  );

  const cellHeight = useDevelopCellHeight((s) => s.cellHeight);
  const {
    setOpenSummaryDrawer,
    failedToGenerateData,
    setFailedToGenerateData,
    syntheticGenerationError,
    setSyntheticGenerationError,
    failureReason,
    setFailureReason,
  } = useEditSyntheticDataStore();

  // Grid Options
  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      filter: false,
      resizable: true,
      cellStyle: {
        padding: 0,
        height: "100%",
        display: "flex",
        flex: 1,
        flexDirection: "column",
      },
      cellClassRules: versionCellClassRules,
      tooltipValueGetter: versionCellTooltip,
      // R4 D25 (was G9 / MUST 6 / DG#30, versioned grid only): in every grid
      // mode, while no cell is being edited every printable key and Enter
      // are shortcuts (they bubble to useShortcuts; `?` opens the sheet),
      // never "start typing". Editing: F2, double-click, Edit.
      // Space stays with the grid: it ticks the row, as the grid announces.
      // Tab at the last editable cell of the last row commits and stays on
      // the cell instead of handing focus to the unsaved-changes bar.
      suppressKeyboardEvent: (params) =>
        suppressTabAtGridEnd(params) ||
        (params.event?.key !== " " && suppressGridTyping(params)),
    }),
    [],
  );
  isProcessingSyntheticData;
  const [readFailure, setReadFailure] = useState(null);
  const [datasetTotalRows, setDatasetTotalRows] = useState(0);

  // Reset row selection when dataset changes or component unmounts (tab switch)
  useEffect(() => {
    useDevelopSelectedRowsStore.getState().setToggledNodes([]);
    useDevelopSelectedRowsStore.getState().setSelectAll(false);
    gridApiRef.current?.api?.setServerSideSelectionState?.({
      selectAll: false,
      toggledNodes: [],
    });
    gridApiRef.current?.api?.deselectAll?.();
    return () => {
      useDevelopSelectedRowsStore.getState().setToggledNodes([]);
      useDevelopSelectedRowsStore.getState().setSelectAll(false);
    };
  }, [dataset]);

  // Select all covers the rows it was ticked under. When the grid shows others
  // (a filter, a search, a sort, a version, the rows added since one), the bar
  // would keep the old count and act on other rows. Watch the stores and the
  // URL the description reads: not every filter reset tells the grid.
  const versionParam = searchParams.get("version");
  const shownKeyRef = useRef(null);
  useEffect(() => {
    const clearSelectAll = () => {
      const next = describeShownRows(dataset, {
        versioned,
        sort: sortFor(getDataGridView(dataset).sort),
      }).key;
      const previous = shownKeyRef.current;
      if (next === previous) return;
      shownKeyRef.current = next;
      if (previous === null) return;
      // Even a switch away and back supersedes the previous view's poll.
      supersedePolls();
      // A refused read was of the earlier rows: read the ones asked for now.
      setReadFailure(null);
      if (!useDevelopSelectedRowsStore.getState().selectAll) return;
      useDevelopSelectedRowsStore.setState({
        toggledNodes: [],
        selectAll: false,
      });
      const api = gridApiRef.current?.api;
      if (isGridApiLive(api)) {
        api.setServerSideSelectionState?.({
          selectAll: false,
          toggledNodes: [],
        });
        api.deselectAll();
      }
    };
    clearSelectAll();
    const stops = [
      useDevelopFilterStore,
      useDevelopSearchStore,
      useDataGridViewStore,
      useAsOfViewStore,
    ].map((store) => store.subscribe(clearSelectAll));
    return () => stops.forEach((stop) => stop());
  }, [dataset, versioned, versionParam, supersedePolls]);

  const activeDataSourceRef = useRef(null);

  const destroyActiveDataSource = useCallback(() => {
    supersedePolls();
    activeDataSourceRef.current?.destroy?.();
    activeDataSourceRef.current = null;
  }, [supersedePolls]);

  const attachDataSource = useCallback(
    (api) => {
      if (!api || api.isDestroyed?.()) return null;
      destroyActiveDataSource();
      const dataSource = getDataSource(
        queryClient,
        dataset,
        setFailedToGenerateData,
        updateRefreshing,
        updateProcessingSyntheticData,
        overlayTimeoutRef,
        versioned,
        setReadFailure,
        setFailureReason,
        setDatasetTotalRows,
        isPollingRun,
        handlePageResultLoaded,
      );
      activeDataSourceRef.current = dataSource;
      api.setGridOption("serverSideDatasource", dataSource);
      return dataSource;
    },
    [
      dataset,
      destroyActiveDataSource,
      handlePageResultLoaded,
      isPollingRun,
      queryClient,
      setFailedToGenerateData,
      setFailureReason,
      updateRefreshing,
      updateProcessingSyntheticData,
      versioned,
    ],
  );

  useEffect(() => {
    attachDataSource(gridApiRef.current?.api);
    return destroyActiveDataSource;
  }, [attachDataSource, destroyActiveDataSource]);

  const onGridReady = useCallback(
    (params) => {
      attachDataSource(params.api);
      params.api.setGridOption("onSelectionChanged", onRowSelectionChanged);
      params.api.setGridOption("onColumnHeaderClicked", onHeaderClicked);
    },
    [attachDataSource],
  );

  const {
    data: tableData,
    isPending: isLoadingTable,
    refetch: refetchTableData,
  } = useQuery(
    getDatasetQueryOptions(dataset, 0, [], [], "", {
      enabled: false,
    }),
  );

  // send refetch to provider
  useEffect(() => {
    if (refetchTableData) {
      setRefetchTable(refetchTableData);
    }
  }, [refetchTableData, setRefetchTable]);

  const { data: averageMetaData, refetch: refreshAverage } = useQuery({
    queryKey: ["dataset-detail-average", dataset],
    queryFn: () =>
      axios.get(endpoints.develop.getDatasetDetail(dataset), {
        params: {
          column_config_only: true,
        },
      }),
    select: (d) => ({
      columnConfig:
        d.data?.result?.column_config ?? d.data?.result?.columnConfig,
      isProcessingData: getResultIsProcessingData(d.data?.result),
    }),
    staleTime: Infinity,
  });

  const { mutate: updateDataset } = useMutation({
    mutationFn: (d) => axios.put(endpoints.develop.updateDataset(dataset), d),
  });

  const bottomRow = useMemo(() => {
    return getAverageColumnConfig(
      averageMetaData?.columnConfig,
      tableData?.data?.result?.table,
    );
  }, [averageMetaData?.columnConfig, tableData?.data?.result?.table]);

  const dataTypeDefinitions = useMemo(getTypeDefinitions, []);

  const { data: datasetList } = useDevelopDatasetList();

  const currentDataset = datasetList?.find((v) => v.datasetId === dataset);

  const isSyntheticDataset = getResultIsSyntheticDataset(
    tableData?.data?.result,
  );

  const statusBar = useMemo(() => {
    return isSyntheticDataset && !processingComplete
      ? undefined
      : {
          statusPanels: [
            {
              statusPanel: DataTabStatusBar,
              statusPanelParams: { datasetId: dataset, versioned },
              align: "left",
              key: "rowCounter",
            },
          ],
        };
  }, [isSyntheticDataset, processingComplete, dataset, versioned]);

  const asOf = useAsOfGrid({ versioned });
  // The processing refresh reads live pages: held while a `?version=` link
  // resolves or is unavailable. Scenario grids never read versions.
  const versionsOffered = isDevelopEndpointOffered(
    endpoints?.develop?.versions?.list,
  );
  const classicWrites = usesClassicDatasetWrites(
    gridWritesClassic(),
    endpoints,
  );
  const asOfLink = useAsOfVersion(dataset, {
    enabled:
      versioned &&
      Boolean(dataset) &&
      searchParams.has("version") &&
      versionsOffered,
  });
  const liveRowsHeld = versioned && asOfLink.liveRowsHeld;
  const columnConfig = useMemo(() => {
    if (averageMetaData?.isProcessingData) {
      return averageMetaData?.columnConfig ?? [];
    }
    const tc = getResultColumnConfig(tableData?.data?.result);
    return asOf.columnsFor(
      tc?.length ? tc : averageMetaData?.columnConfig ?? [],
    );
  }, [
    tableData?.data?.result?.column_config,
    averageMetaData?.columnConfig,
    averageMetaData?.isProcessingData,
    asOf,
  ]);

  // Every way to a version's saved rows (the chip, a link, Back, "Rows added
  // after vN") and every way to set a filter over them ends here.
  const savedRowsShown = useSavedRowsShown(dataset, versionParam) && versioned;
  const datasetColumns = averageMetaData?.columnConfig;
  useEffect(() => {
    if (!savedRowsShown) return undefined;
    const clear = () => clearNonSnapshotFilters(dataset, datasetColumns);
    clear();
    const stops = [useDevelopFilterStore, useDataGridViewStore].map((store) =>
      store.subscribe(clear),
    );
    return () => stops.forEach((stop) => stop());
  }, [dataset, savedRowsShown, datasetColumns]);

  const {
    clearWaveSurferCache,
    getWaveSurferInstance,
    removeWaveSurferInstance,
    storeWaveSurferInstance,
    updateWaveSurferInstance,
  } = useWavesurferCache();

  useEffect(() => {
    // Return a cleanup function to clear cache on component unmount
    return () => {
      clearWaveSurferCache();
    };
  }, [clearWaveSurferCache]); // Dependency array includes the stable callback

  // The dataset page versions hand edits; scenario grids (datasetId prop)
  // keep writing immediately.
  const onCellValueChanged = datasetId
    ? onCellValueChangedWrapper(queryClient, dataset)
    : versionedCellEdit({
        datasetId: dataset,
        fallback: onCellValueChangedWrapper(queryClient, dataset),
        // v2.1 g8 (stage:multimodal-data): a media save on the dataset page
        // is one pending change, never also an immediate update_cell_value.
        mediaPending: true,
        classicWrites,
      });

  const hasInitialStatus = Boolean(
    hasLoadedPageResult || tableData?.data?.result,
  );
  const isSyntheticBlocked =
    isSyntheticProcessing ||
    (isSyntheticDataset && !processingComplete) ||
    getResultIsSyntheticGenerating(tableData?.data?.result);
  const canAddColumn =
    hasInitialStatus &&
    !isViewerRole &&
    !asOf?.isAsOf &&
    !asOfLink.isAsOf &&
    !liveRowsHeld &&
    !averageMetaData?.isProcessingData &&
    !isStoreProcessingData &&
    !getResultIsProcessingData(tableData?.data?.result) &&
    !isSyntheticBlocked;
  const canAddColumnRef = useRef(canAddColumn);
  canAddColumnRef.current = canAddColumn;

  const columnDefs = useMemo(() => {
    if (
      (isLoadingTable && columnConfig.length === 0) ||
      averageMetaData?.isProcessingData
    ) {
      return toGridColumnDefs(getDefaultColDefs());
    }
    const grouping = {};
    for (const eachCol of columnConfig) {
      const sourceId = getColumnSourceId(eachCol);
      const originType = getColumnOriginType(eachCol);
      if (
        sourceId &&
        (originType === "evaluation" || originType === "evaluation_reason")
      ) {
        if (!grouping[sourceId]) {
          grouping[sourceId] = [eachCol];
        } else {
          grouping[sourceId].push(eachCol);
        }
      } else {
        grouping[eachCol?.id] = [eachCol];
      }
    }

    // Ensure evaluation columns come before evaluation_reason in each
    // group so the result renders by default (not the reason).
    for (const key of Object.keys(grouping)) {
      const grp = grouping[key];
      if (grp.length > 1) {
        grp.sort((a, b) => {
          const aType = a.originType || a.origin_type || "";
          const bType = b.originType || b.origin_type || "";
          if (aType === "evaluation" && bType !== "evaluation") return -1;
          if (bType === "evaluation" && aType !== "evaluation") return 1;
          return 0;
        });
      }
    }

    const columnMap = [];

    for (const [_, cols] of Object.entries(grouping)) {
      if (cols.length === 1) {
        const eachCol = enhanceCol(cols[0], averageMetaData?.columnConfig);
        columnMap.push(
          getColumnConfig({
            eachCol,
            dataset,
            queryClient,
            getWaveSurferInstance,
            storeWaveSurferInstance,
            removeWaveSurferInstance,
            updateWaveSurferInstance,
            isViewerRole,
            versioned,
            layout,
          }),
        );
      } else {
        let eachCol = enhanceCol(cols[0], averageMetaData?.columnConfig);
        let children = null;
        // showSummary is keyed by sourceId (the stable eval binding id),
        // not by the ag-grid column id — the column id would otherwise flip
        // between the evaluation / evaluation_reason child column ids once
        // the grouping is applied.
        const groupKey = getColumnSourceId(eachCol) || eachCol.id;
        if (showSummary.includes(groupKey)) {
          eachCol = enhanceCol(
            cols.find((v) => getColumnOriginType(v) === "evaluation"),
            averageMetaData?.columnConfig,
          );
          children = cols.map((v) =>
            getColumnConfig({
              eachCol: v,
              dataset,
              queryClient,
              getWaveSurferInstance,
              storeWaveSurferInstance,
              removeWaveSurferInstance,
              updateWaveSurferInstance,
              isViewerRole,
              versioned,
              layout,
            }),
          );
        }
        logger.debug({ children });
        columnMap.push(
          getColumnConfig({
            eachCol,
            ...(children && { children }),
            dataset,
            queryClient,
            getWaveSurferInstance,
            storeWaveSurferInstance,
            removeWaveSurferInstance,
            updateWaveSurferInstance,
            isViewerRole,
            versioned,
            layout,
          }),
        );
      }
    }
    const locked = asOf.lockColumns(columnMap);
    // HO D7: an Expression column is computed (not edited in place) and
    // its header menu opens its own form.
    if (!versioned)
      return toGridColumnDefs(locked.map(withExpressionColumnDef));
    // One menu per column (A1-10): the column's own actions, then the
    // one-view header items (Sort, Freeze, Move, Hide, Columns…, Reset),
    // then AG's autosize.
    const menuFor = (def) => ({
      ...def,
      mainMenuItems: (params) => {
        const id = params.column?.getColId?.();
        const known = layoutRef.current.catalog.some((c) => c.id === id);
        if (!known && typeof def.mainMenuItems === "function")
          return def.mainMenuItems(params);
        const own = columnActionMenuItems(
          params.column?.getColDef?.()?.context?.col ??
            params.column?.getColDef?.()?.col,
          isViewerRole,
          {
            versioned,
            datasetId: dataset,
            queryClient,
          },
        ).filter((i, k, all) => i !== "separator" || k < all.length - 1);
        return [
          ...own,
          ...(own.length ? ["separator"] : []),
          ...shaping.getMainMenuItems(params),
          "separator",
          "autoSizeThis",
          "autoSizeAll",
        ];
      },
      ...(def.children && { children: def.children.map(menuFor) }),
    });
    return toGridColumnDefs([
      ...withSystemColumns(locked.map(menuFor).map(withExpressionColumnDef), {
        dataset,
        // The split list can be in the cache from another reader.
        hasSplits:
          isSurfaceShown("dataset.splits") &&
          (splitData?.splits?.length ?? 0) > 0,
        wrap: rowHeightFor(gridView.density) == null,
        collab: collabColumnIds,
      }),
      // Hide `+` on read-only views (viewer/ACL, historical `?version=N`, processing, or synthetic generation).
      ...(canAddColumn
        ? [addColumnDef(dataset, { canAdd: () => canAddColumnRef.current })]
        : []),
    ]);
  }, [
    canAddColumn,
    asOf,
    columnConfig,
    averageMetaData?.columnConfig,
    showSummary,
    isLoadingTable,
    getWaveSurferInstance,
    storeWaveSurferInstance,
    removeWaveSurferInstance,
    updateWaveSurferInstance,
    dataset,
    queryClient,
    averageMetaData?.isProcessingData,
    versioned,
    gridView.density,
    splitData?.splits?.length,
    isViewerRole,
    shaping,
    layout,
    collabColumnIds,
  ]);

  const isData = useMemo(() => {
    const isSdk = Boolean(
      tableData?.data?.result?.dataset_config?.is_sdk ??
        tableData?.data?.result?.datasetConfig?.isSdk,
    );
    if (tableData === undefined) return true;
    return Boolean(!isSdk || tableData?.data?.result?.table.length);
  }, [tableData]);

  const refreshRowsManual = useCallback(async () => {
    const api = gridApiRef.current?.api;
    if (!isGridApiLive(api)) return;
    const currentView = () =>
      describeShownRows(dataset, { versioned, sort: gridSort(api) });
    const shown = currentView();
    // This reads the latest table; a version's saved rows never change.
    if (shown.view) return;
    // Compare with the newest accepted response. If every read takes
    // longer than one tick, a newer pending request must not starve the grid.
    const generation = ++polls.current.issued;
    const isCurrent = () =>
      generation >= polls.current.accepted &&
      gridApiRef.current?.api === api &&
      isGridApiLive(api) &&
      currentView().key === shown.key;
    const pollingRun = isPollingRun();
    const cacheBlockState = api.getCacheBlockState();

    // Get only loaded/active blocks
    const activePages = Object?.entries(cacheBlockState || {})
      .filter(([_, state]) => state?.pageStatus === "loaded")
      .map(([page]) => parseInt(page));

    // Get the currently visible page
    const firstDisplayedRow = Math.max(
      0,
      api.getFirstDisplayedRowIndex?.() ?? 0,
    );
    const pageSize = DATASET_ROWS_LIMIT;
    const currentPage = Math.floor(firstDisplayedRow / pageSize);

    // Refresh current page + adjacent pages (only those that are loaded)
    let pagesToRefresh = [
      Math.max(0, currentPage - 1),
      currentPage,
      currentPage + 1,
    ].filter((p) => activePages.includes(p));

    // If no pages to refresh, we can't exit early coz we need to get percentage for synthetic data
    if (pagesToRefresh.length === 0) {
      pagesToRefresh = [0];
    }

    const { search, sort, filters: validFilters } = shown;

    const maxActivePage = activePages.length
      ? Math.max(...activePages)
      : currentPage;
    const totalRowCount = api.getGridOption("context")?.totalRowCount;
    const lastPage = totalRowCount
      ? Math.ceil(totalRowCount / DATASET_ROWS_LIMIT) - 1
      : maxActivePage;
    const endPage = Math.min(maxActivePage + 2, lastPage);
    for (let p = Math.max(0, currentPage - 1); p <= endPage; p++) {
      const { queryKey } = getDatasetQueryOptions(
        dataset,
        p,
        validFilters,
        sort,
        search,
        {},
      );
      // A run poll reads the page directly below. A concurrent observer
      // refetch could overwrite a fresh failed count with a cached one.
      queryClient.invalidateQueries({
        queryKey,
        exact: true,
        refetchType: pollingRun ? "none" : "active",
      });
    }

    // Process pages in batches of 3 to avoid overwhelming the server
    const totalPages = pagesToRefresh.length;
    let pollSawPage = false;
    let pollSawChange = false;
    let pollHadBaseline = false;

    for (let i = 0; i < totalPages; i += BATCH_SIZE) {
      try {
        const currentBatchPages = Array.from(
          new Set(
            pagesToRefresh.slice(i, Math.min(i + BATCH_SIZE, totalPages)),
          ),
        );

        for (const p of currentBatchPages) {
          const queryOptions = getDatasetQueryOptions(
            dataset,
            p,
            validFilters,
            sort,
            search,
            {},
          );
          const headerKey = getDatasetQueryKey(dataset, 0, [], [], "");
          const before = queryClient.getQueryState(headerKey);
          // A previous block in this batch may already have ended the run
          // and started the first-page refetch. Still paint the other blocks.
          const wasPollingRun = pollingRun && isRefreshingColumns.current;
          const writeVersionBefore = getCellWriteDatasetVersion(dataset);
          const startedAt = Date.now();
          const data = await queryOptions.queryFn();
          // Direct polls bypass Query cancellation. Discard old rows before
          // changing the timer, headers, synthetic state or grid nodes.
          if (!isCurrent()) return;
          if (
            wasPollingRun &&
            queryClient.getQueryState(headerKey)?.dataUpdateCount !==
              before?.dataUpdateCount
          ) {
            return;
          }
          polls.current.accepted = generation;
          const result = data?.data?.result;
          const processingData = getResultIsProcessingData(result);
          const rows = processingData
            ? DUMMY_ROWS
            : applyPendingCellWrites(dataset, result?.table, {
                sinceVersion: writeVersionBefore,
              });

          const columnConfig = processingData
            ? getDefaultColDefs()
            : getResultColumnConfig(result);

          if (getResultIsSyntheticDataset(result)) {
            const syntheticStatus = getResultSyntheticStatus(result);
            if (syntheticStatus === "failed") {
              setFailedToGenerateData(true);
              setSyntheticGenerationError(getResultSyntheticError(result));
              isProcessingSyntheticData.current = false;
              setIsSyntheticProcessing(false);
              isRefreshingColumns.current = false;
              api.showLoadingOverlay();
              return;
            }
            const initialState = isProcessingSyntheticData.current;
            const percentage = getResultSyntheticPercentage(result);
            const stillGenerating = percentage !== 100;
            isProcessingSyntheticData.current = stillGenerating;
            setIsSyntheticProcessing(stillGenerating);
            setProcessingComplete(!stillGenerating);
            setHasLoadedPageResult(true);
            api.syntheticDatasetPercentage = percentage;
            // Need one complete purged refresh with fresh data so top rows do not stay in loading state
            if (initialState !== isProcessingSyntheticData.current) {
              queryClient.setQueryData(queryOptions.queryKey, data);
              api.refreshServerSide({ purge: true });
              return;
            }
          }

          const wereComing = areRowsComing.current;
          areRowsComing.current = hasRowsToCome(result);
          isRefreshingColumns.current =
            syncAndCheckRefresh(
              queryClient,
              headerKey,
              before,
              columnConfig,
              false,
              wasPollingRun && !processingData,
              p === 0 && shown.plain
                ? { counts: result?.metadata?.counts, startedAt }
                : null,
            ) || areRowsComing.current;

          if (!isRefreshingColumns.current) {
            unchangedPollTicksRef.current = 0;
            lastPollFingerprintsRef.current.clear();
            refreshAverage();
          } else {
            const fingerprint = buildPollFingerprint(
              result,
              columnConfig,
              processingData,
            );
            const prevFingerprint = lastPollFingerprintsRef.current.get(p);
            pollSawPage = true;
            if (prevFingerprint !== undefined) {
              pollHadBaseline = true;
              if (prevFingerprint !== fingerprint) {
                pollSawChange = true;
              }
            }
            lastPollFingerprintsRef.current.set(p, fingerprint);
          }

          // An update transaction adds no row: where more came in, every page
          // is read again, with the new count.
          if (
            (wereComing || areRowsComing.current) &&
            result?.metadata?.total_rows !==
              api.getGridOption("context")?.filteredRowCount
          ) {
            queryClient.invalidateQueries({
              queryKey: ["dataset-detail", dataset],
            });
            api.refreshServerSide();
            return;
          }

          // The grid still shows the processing placeholders, which an
          // update transaction cannot replace (their ids match no real row).
          // The refresh fired when processing ended may have been answered
          // by a page request sent before it ended, so reload the grid from
          // this response instead.
          if (
            !processingData &&
            useProcessingStore.getState().isProcessingData
          ) {
            queryClient.setQueryData(queryOptions.queryKey, data);
            api.refreshServerSide();
            continue;
          }

          if (rows?.length === 0) {
            api.refreshServerSide({ purge: true });
            if (p === 0) {
              const existingContext = api.getGridOption("context") ?? {};
              api.setGridOption("context", {
                ...existingContext,
                totalRowCount: 0,
                filteredRowCount: 0,
              });
            }
          }
          const transaction = {
            update: rows,
          };

          // if we are getting processing percentage for synthetic data we don't to put data in the grid hence returning early
          if (
            getResultIsSyntheticDataset(result) &&
            isProcessingSyntheticData.current === true
          ) {
            return;
          }

          if (!isCurrent()) return;
          api.applyServerSideTransaction(transaction);
        }
      } catch (e) {
        if (!isCurrent()) return;
        // Surface enough context to distinguish this error from other
        // AG-Grid spam when `debug` is enabled — tagged so a
        // "refreshRowsManual" console filter finds it.
        logger.error("[refreshRowsManual] failed", {
          dataset,
          message: e instanceof Error ? e.message : String(e),
          stack: e instanceof Error ? e.stack : undefined,
        });
      }
    }

    if (pollSawPage && isRefreshingColumns.current) {
      if (pollSawChange) {
        unchangedPollTicksRef.current = 0;
      } else if (pollHadBaseline) {
        unchangedPollTicksRef.current += 1;
      } else {
        unchangedPollTicksRef.current = 1;
      }
    }
  }, [
    dataset,
    isPollingRun,
    queryClient,
    refreshAverage,
    setFailedToGenerateData,
    setProcessingComplete,
    setSyntheticGenerationError,
    versioned,
  ]);

  const savedVersionId =
    versioned && asOfLink.isAsOf ? asOfLink.version?.id : null;
  useEffect(() => {
    if (liveRowsHeld || savedVersionId) {
      supersedePolls();
      return undefined;
    }
    let cancelled = false;
    let timeoutId = null;
    const scheduleNext = () => {
      if (cancelled) return;
      const isActive =
        isRefreshingColumns.current ||
        isProcessingSyntheticData.current ||
        Boolean(averageMetaData?.isProcessingData);
      const delay = isActive
        ? getPollIntervalMs(unchangedPollTicksRef.current)
        : POLL_BASE_INTERVAL_MS;
      timeoutId = setTimeout(() => {
        if (cancelled) return;
        const shouldPoll =
          isRefreshingColumns.current ||
          isProcessingSyntheticData.current ||
          Boolean(averageMetaData?.isProcessingData);
        if (shouldPoll) {
          refreshRowsManual();
        } else {
          unchangedPollTicksRef.current = 0;
          lastPollFingerprintsRef.current.clear();
        }
        scheduleNext();
      }, delay);
    };
    scheduleNext();
    return () => {
      cancelled = true;
      if (timeoutId) clearTimeout(timeoutId);
    };
  }, [
    averageMetaData?.isProcessingData,
    liveRowsHeld,
    savedVersionId,
    refreshRowsManual,
    supersedePolls,
  ]);

  useEffect(() => {
    if (wasProcessingData.current && !averageMetaData?.isProcessingData) {
      // The cached pages were read while processing (the filter box's
      // observer refetches them on every poll), and getRows serves any
      // page that is not invalidated, so mark them stale before reloading.
      queryClient.invalidateQueries({ queryKey: ["dataset-detail", dataset] });
      gridApiRef.current?.api?.refreshServerSide();
    }
    wasProcessingData.current = Boolean(averageMetaData?.isProcessingData);
  }, [
    averageMetaData?.isProcessingData,
    refetchTableData,
    queryClient,
    dataset,
  ]);

  const onColumnChanged = useCallback(
    (params) => {
      if (
        (!params.finished && params.type === "columnMoved") ||
        params.source === "gridOptionsChanged"
      ) {
        return;
      }

      // System columns (Row, Splits, Source, Updated) are view-only: their
      // visibility lives in localStorage, never in the dataset's column config.
      const newColumnOrder = params.api
        .getColumnState()
        .filter(
          ({ colId }) =>
            colId !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN &&
            !String(colId).startsWith("system:"),
        );

      queryClient.setQueryData(
        getDatasetQueryKey(dataset, 0, [], [], ""),
        (oldData) => {
          if (!oldData?.data?.result) return oldData;
          const existingColumnOrder = getResultColumnConfig(
            oldData?.data?.result,
          );
          const colDefMap = existingColumnOrder.reduce((acc, col) => {
            acc[col.id] = col;
            return acc;
          }, {});
          const newState = newColumnOrder.map((state) => {
            const pinned =
              params.type === "columnPinned" &&
              params.column?.colId === state.colId
                ? params?.pinned
                : getColumnIsFrozen(colDefMap[state.colId]);

            const visible =
              params.type === "columnVisible" &&
              params.column?.colId === state.colId
                ? params.visible
                : getColumnIsVisible(colDefMap[state.colId]);

            return {
              ...colDefMap[state.colId],
              is_frozen: pinned,
              is_visible: visible,
            };
          });

          return {
            ...oldData,
            data: {
              ...oldData.data,
              result: { ...oldData.data.result, column_config: newState },
            },
          };
        },
      );

      if (params?.type === "columnPinned" && params?.pinned) {
        if (params?.pinned === "left") {
          trackEvent(Events.columnPinnedClicked, {
            [PropertyName.status]: "pin left",
          });
        } else if (params?.pinned === "right") {
          trackEvent(Events.columnPinnedClicked, {
            [PropertyName.status]: "pin right",
          });
        }
      }

      const filteredColumnOrder = [];
      const columnConfig = {};
      const hiddenColumns = [];

      for (const column of newColumnOrder) {
        if (column.colId !== "checkbox") {
          filteredColumnOrder.push(column.colId);
          columnConfig[column.colId] = {
            is_visible: !column.hide,
            is_frozen: column?.pinned,
          };
          if (column.hide) {
            const columnDef = params.api.getColumnDef(column.colId); // Get column definition
            const columnName =
              columnDef?.headerName || columnDef?.field || column.colId; // Get column name
            hiddenColumns.push(columnName);
          }
        }
      }
      trackEvent(Events.columnDeselectionSuccessful, {
        dataset_name: currentDataset?.name,
        deselected_columms_name: hiddenColumns,
      });

      // @ts-ignore
      updateDataset({
        dataset_name: currentDataset?.name,
        column_order: filteredColumnOrder,
        column_config: columnConfig,
      });
    },
    [currentDataset, queryClient, updateDataset, dataset],
  );

  const phone = usePhone();
  const doubleClickCellEdit = useCallback(
    (event) => {
      if (isViewerRole) return;
      // Every media type opens its own editor (integration C1): a filled PDF opens
      // the file dialog, not a raw-URL textarea; images open EditImages.
      if (
        opensMediaEditor(event, {
          selectionColumnId: APP_CONSTANTS.AG_GRID_SELECTION_COLUMN,
        })
      ) {
        setEditCell({ ...event });
        return;
      }
      // On a phone a text cell edits in a bottom sheet, not the grid popup.
      if (
        opensTextSheet(event, {
          phone,
          selectionColumnId: APP_CONSTANTS.AG_GRID_SELECTION_COLUMN,
        })
      ) {
        event.api?.stopEditing?.(true);
        setEditCell({ ...event });
      }
    },
    [setEditCell, isViewerRole, phone],
  );

  const debounceCellClick = (handler, event, delay = 250) => {
    performedClicks.current++;
    clickTimeout.current = setTimeout(() => {
      if (performedClicks.current === 1) {
        performedClicks.current = 0;
        handler(event);
      } else {
        performedClicks.current = 0;
      }
    }, delay);
    if (performedClicks.current > 1 && clickTimeout.current) {
      clearTimeout(clickTimeout.current);
    }
  };

  useEffect(() => {
    return () => {
      if (overlayTimeoutRef.current) {
        clearTimeout(overlayTimeoutRef.current);
        overlayTimeoutRef.current = null;
      }
      clearTimeout(rowOpenTimer.current);
      clearTimeout(focusFollowTimer.current);
    };
  }, []);

  // Pending edits repaint their cells; added / deleted rows reload page 0.
  useEffect(() => {
    if (!versioned) return undefined;
    let prev = useChangeSetStore.getState().getOps(dataset);
    return useChangeSetStore.subscribe((state) => {
      const ops = state.sets[dataset]?.ops ?? [];
      if (ops === prev) return;
      const rowsShape = (list) =>
        JSON.stringify(
          list
            .filter((o) => o.op === "add_row" || o.op === "delete_rows")
            .map((o) => [o.op, o.temp_id, o.row_ids]),
        );
      const reload = rowsShape(ops) !== rowsShape(prev);
      // Values typed into a pending new row change its op, not the grid's
      // copy of the row: hand the row node the rebuilt row.
      const typedNew = reload
        ? []
        : ops.filter((o) => o.op === "add_row" && !prev.includes(o));
      const previousOps = prev;
      prev = ops;
      const api = gridApiRef.current?.api;
      if (!api || api.isDestroyed?.()) return;
      if (reload) api.refreshServerSide({ purge: false });
      typedNew.forEach((o) =>
        api.getRowNode?.(o.temp_id)?.setData?.(pendingRowFromOp(o)),
      );
      repaintForOps(api, previousOps, ops);
    });
  }, [versioned, dataset]);

  // Toolbar toggles (Failed only, Splits, Errored cells) and the R2 system
  // pills (Rows, Source, Project, Invalid rows only) re-query the grid.
  const systemFilterKey = versioned
    ? JSON.stringify([
        gridView.failedOnly,
        gridView.failedEvalIds ?? [],
        gridView.splitIds,
        gridView.cellErrorOnly,
        gridView.rowIds ?? [],
        gridView.sourceKind ?? null,
        gridView.sourceProject ?? null,
        gridView.invalidOnly ?? false,
        gridView.hydratedAt ?? 0,
      ])
    : "";
  const firstFilterKey = useRef(true);
  useEffect(() => {
    if (!versioned) return;
    if (firstFilterKey.current) {
      firstFilterKey.current = false;
      return;
    }
    gridApiRef.current?.api?.onFilterChanged();
  }, [versioned, systemFilterKey]);

  // Density: new fixed height, or auto height for Wrap.
  const rowHeight = versioned
    ? rowHeightFor(gridView.density) ?? undefined
    : defaultRowHeightMapping[cellHeight]?.height;
  useEffect(() => {
    if (!versioned) return;
    syncGridRowDensity(gridApiRef.current?.api);
  }, [versioned, gridView.density]);

  // The open row is highlighted.
  const prevOpenRow = useRef(null);
  useEffect(() => {
    if (!versioned) return;
    const api = gridApiRef.current?.api;
    if (!isGridApiLive(api)) return;
    const nodes = [prevOpenRow.current, openRowId]
      .map((id) => (id ? api.getRowNode(id) : null))
      .filter(Boolean);
    prevOpenRow.current = openRowId;
    if (nodes.length) api.redrawRows({ rowNodes: nodes });
  }, [versioned, openRowId]);

  const openRowFromGrid = useCallback(
    (id, opts) => {
      if (!id) return;
      openRow(id, opts);
    },
    [openRow],
  );

  const contextMenuItems = useCallback(
    (params) => {
      if (!versioned) return params.defaultItems;
      const filterTypeFor = (colDef) => {
        const dt = colDef?.dataType;
        if (dt === "float" || dt === "integer") return "number";
        if (dt === "datetime") return "datetime";
        return "text";
      };
      const formatFilterValue = (value, colDef) => {
        if (colDef?.dataType === "datetime") {
          const d = value instanceof Date ? value : new Date(value);
          if (!Number.isNaN(d.getTime())) {
            const pad = (n) => String(n).padStart(2, "0");
            return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
          }
        }
        return typeof value === "string" ? value : JSON.stringify(value);
      };
      return buildCellContextMenu(params, {
        splits: splitData?.splits ?? [],
        ops: useChangeSetStore.getState().getOps(dataset),
        handlers: {
          filterTo: (colId, value, colDef) =>
            addColumnFilter(params.api, {
              columnId: colId,
              filterType: filterTypeFor(colDef),
              filterOp:
                colDef?.dataType === "json" || colDef?.dataType === "array"
                  ? "contains"
                  : "equals",
              filterValue: formatFilterValue(value, colDef),
            }),
          exclude: (colId, value, colDef) =>
            addColumnFilter(params.api, {
              columnId: colId,
              filterType: filterTypeFor(colDef),
              filterOp: "not_equals",
              filterValue: formatFilterValue(value, colDef),
            }),
          showAllIn: (colId, value) =>
            addColumnFilter(params.api, {
              columnId: colId,
              filterType: "text",
              filterOp: "equals",
              filterValue: value,
            }),
          openRow: (id) => openRowFromGrid(id),
          copyValue: (text) => copyGridText(text, "Value copied"),
          copyRowLink: (id) =>
            copyGridText(
              `${window.location.origin}/dashboard/develop/${dataset}?tab=data&row=${id}`,
              "Row link copied",
            ),
          addToQueue: (id) => {
            const { x, y } = lastPointer.current;
            setQueueTarget({
              rowIds: [id],
              anchorEl: {
                nodeType: 1,
                getBoundingClientRect: () => new DOMRect(x, y, 0, 0),
              },
            });
          },
          toggleSplit: async (id, splitId, on) => {
            const splitsUrl = endpoints.develop?.splits?.list?.(dataset);
            if (!splitsUrl) {
              enqueueSnackbar("Splits are not available in this build", {
                variant: "info",
              });
              return;
            }
            const change = {
              add: on ? [splitId] : [],
              remove: on ? [] : [splitId],
            };
            try {
              await axios.post(`${splitsUrl}membership/`, {
                row_ids: [id],
                ...change,
              });
              // An older version keeps its own splits: only live rows change.
              if (!asOfLink.isAsOf)
                showSplitMembership(params.api, [id], change);
              await invalidateDatasetSplits(queryClient, dataset);
              params.api.refreshServerSide({ purge: false });
              enqueueSnackbar("Split membership saved", { variant: "success" });
            } catch {
              enqueueSnackbar("Couldn't save split membership", {
                variant: "error",
              });
            }
          },
          manageSplits: () => setManageSplitsOpen(true),
          commentOnRow: (id) =>
            setSearchParams((p) => commentDeepLink(p, id), { replace: false }),
          translateCell: (id, colId) =>
            setSearchParams((p) => translateCellDeepLink(p, id, colId)),
          // Where assigning is not offered, one info notice instead of
          // the dialog (collabOffer.js).
          assignRow: (id) =>
            assignRowOrSay(id, { open: setAssignRowId, say: enqueueSnackbar }),
        },
        collab: {
          canAssign,
          assignReason: roleViewer
            ? "Viewers can't assign rows"
            : accessReason("edit"),
        },
      });
    },
    [
      versioned,
      queryClient,
      splitData,
      dataset,
      openRowFromGrid,
      setManageSplitsOpen,
      setSearchParams,
      canAssign,
      roleViewer,
      accessReason,
      asOfLink.isAsOf,
    ],
  );

  const handleClearFilters = useCallback(() => {
    clearDataGridFilters(dataset);
    const next = new URLSearchParams(searchParams);
    FILTER_PARAMS.forEach((key) => next.delete(key));
    setSearchParams(next, { replace: true });
    queryClient.removeQueries({ queryKey: ["dataset-detail", dataset] });
    setReadFailure(null);
  }, [dataset, queryClient, searchParams, setSearchParams]);

  if (readFailure?.datasetId === dataset) {
    const shown = describeShownRows(dataset, { versioned });
    // The URL too: a filter in it that never reached the grid's stores would
    // come back on the next load.
    const narrowed =
      shown.filters.length > 0 ||
      Boolean(shown.search.trim()) ||
      FILTER_PARAMS.some((key) => searchParams.get(key));
    return (
      <DatasetReadError
        error={readFailure.error}
        onRetry={() => setReadFailure(null)}
        onClearFilters={narrowed ? handleClearFilters : undefined}
      />
    );
  }

  const gridSnapshotWarning = getGridSnapshotWarning(datasetTotalRows);

  return (
    <AudioPlaybackProvider>
      {gridSnapshotWarning && (
        <Alert
          severity="warning"
          data-testid="dataset-version-size-warning"
          sx={{ mx: 2, my: 1 }}
        >
          {gridSnapshotWarning}
        </Alert>
      )}
      <DataTabLayout>
        <Box
          className={`ag-theme-quartz dataset-table${
            versioned && _viewOptions.showCheckbox
              ? ` ${hoverSelectClass(hasSelection)}`
              : ""
          }`}
          id="fa-data-grid-shell"
          onMouseDownCapture={() => {
            pointerDownAt.current = Date.now();
          }}
          sx={{
            position: "relative",
            flex: 1,
            padding: "12px",
            paddingTop: "8px",
            backgroundColor: "background.paper",
            // Scrolled to the end, the last row sits above the floating
            // selection bar.
            ...gridEndClearOfSelectionBarSx,
            // Filter chips and pills stack above the grid; the grid takes
            // the rest instead of overflowing the page.
            ...(versioned && {
              display: "flex",
              flexDirection: "column",
              minHeight: 0,
              minWidth: 0,
              // The pinned Row column ends at a visible edge (390 px).
              ...pinnedEdgeSx,
              // One view (§3.2): a header's ⋮ shows on header hover or
              // focus (or while its menu is open); right-click and
              // Shift+F10 open the same menu.
              "& .ag-header-cell [aria-label$=' column menu']": {
                opacity: 0,
                transition: "opacity 120ms ease",
              },
              "& .ag-header-cell:hover [aria-label$=' column menu'], & .ag-header-cell:focus-within [aria-label$=' column menu'], & .ag-header-cell.ag-header-active [aria-label$=' column menu']":
                { opacity: 1 },
              "@media (hover: none)": {
                "& .ag-header-cell [aria-label$=' column menu']": {
                  opacity: 1,
                },
              },
            }),
          }}
        >
          <DevelopFilterBox />
          {versioned && <SystemFilterPills datasetId={dataset} />}
          {versioned && (
            <SameOnEveryRowLine datasetId={dataset} columns={columnConfig} />
          )}
          <MultiImageViewerProvider>
            <SingleImageViewerProvider>
              <CompositeEvalDialog />
              {isData === true ? (
                <>
                  <TopBanner />
                  <AgGridReact
                    containerStyle={
                      versioned ? VERSIONED_GRID_CONTAINER : undefined
                    }
                    rowHeight={rowHeight}
                    rowSelection={
                      _viewOptions.showCheckbox ? ROW_SELECTION : undefined
                    }
                    selectionColumnDef={selectionColumnDef}
                    ref={gridApiRef}
                    components={{
                      JsonCellEditor: JsonCellEditor,
                      TextCellEditor: TextCellEditor,
                    }}
                    theme={agTheme}
                    columnDefs={columnDefs}
                    defaultColDef={defaultColDef}
                    pagination={false}
                    cacheBlockSize={DATASET_ROWS_LIMIT}
                    rowBuffer={10}
                    maxBlocksInCache={50}
                    suppressServerSideFullWidthLoadingRow={true}
                    serverSideInitialRowCount={DATASET_ROWS_LIMIT}
                    statusBar={statusBar}
                    rowClassRules={versionRowClassRules}
                    tooltipShowDelay={300}
                    rowModelType="serverSide"
                    onGridReady={(params) => {
                      setGridApi(params.api);
                      gridView.setReady();
                      onGridReady(params);
                      if (versioned) shaping.onGridReady(params);
                    }}
                    {...(versioned && {
                      // The column menu (actions + Sort/Freeze/Move/Hide/
                      // Columns…) is taller than a short grid: let AG's
                      // popups use the page, not the grid box.
                      popupParent: document.body,
                      maintainColumnOrder: shaping.maintainColumnOrder,
                      onNewColumnsLoaded: (params) => {
                        shaping.onNewColumnsLoaded(params);
                        gridView.setReady();
                      },
                      onColumnResized: shaping.onColumnResized,
                    })}
                    onSortChanged={({ api }) => {
                      gridView.setSort(
                        api
                          .getColumnState()
                          .filter((column) => column.sort)
                          .sort(
                            (a, b) => (a.sortIndex ?? 0) - (b.sortIndex ?? 0),
                          )
                          .map(({ colId, sort }) => ({ colId, sort })),
                      );
                    }}
                    onCellValueChanged={onCellValueChanged}
                    getContextMenuItems={
                      versioned ? contextMenuItems : undefined
                    }
                    onCellContextMenu={(e) => {
                      lastPointer.current = {
                        x: e.event?.clientX ?? 0,
                        y: e.event?.clientY ?? 0,
                      };
                    }}
                    onCellKeyDown={(e) =>
                      handleDatasetCellKeyDown(e, {
                        phone,
                        isViewerRole,
                        versioned,
                        openCellEditor: doubleClickCellEdit,
                        openRowFromGrid,
                      })
                    }
                    onCellFocused={(e) => {
                      // While a row is open, ↑/↓ in the grid move it (150 ms).
                      if (!versioned || !openRowId || e.rowIndex == null)
                        return;
                      // Mouse clicks open rows themselves (220 ms timer).
                      if (Date.now() - pointerDownAt.current < 400) return;
                      clearTimeout(focusFollowTimer.current);
                      focusFollowTimer.current = setTimeout(() => {
                        const node = e.api.getDisplayedRowAtIndex(e.rowIndex);
                        const id = node?.data?.row_id;
                        if (id && id !== openRowId && !node.data.__pending)
                          openRowFromGrid(id, { push: false });
                      }, 150);
                    }}
                    onColumnMoved={
                      versioned ? shaping.onColumnMoved : onColumnChanged
                    }
                    onColumnPinned={
                      versioned ? shaping.onColumnPinned : onColumnChanged
                    }
                    onColumnVisible={
                      versioned ? shaping.onColumnVisible : onColumnChanged
                    }
                    dataTypeDefinitions={dataTypeDefinitions}
                    postProcessPopup={postProcessDatasetPopup}
                    isApplyServerSideTransaction={() => true}
                    stopEditingWhenCellsLoseFocus
                    onCellEditingStarted={() => {
                      clearTimeout(rowOpenTimer.current);
                      editingGuardRef.current.active = true;
                    }}
                    onCellEditingStopped={() => {
                      editingGuardRef.current.active = false;
                      editingGuardRef.current.stoppedAt = Date.now();
                    }}
                    onCellDoubleClicked={(e) => {
                      clearTimeout(rowOpenTimer.current);
                      doubleClickCellEdit(e);
                    }}
                    getRowId={({ data }) => {
                      return getRowId(data);
                    }}
                    onCellClicked={(params) => {
                      if (!_viewOptions.showDrawer) {
                        return;
                      }
                      if (params?.column?.getColId() === ADD_COLUMN_COL_ID) {
                        return;
                      }
                      if (
                        editingGuardRef.current.active ||
                        Date.now() - editingGuardRef.current.stoppedAt < 250 ||
                        (params.api?.getEditingCells?.()?.length ?? 0) > 0
                      ) {
                        return;
                      }
                      if (window.__audioClick) {
                        window.__audioClick = false;
                        return;
                      }
                      if (window.__compositeEvalClick) {
                        window.__compositeEvalClick = false;
                        return;
                      }

                      if (window.__jsonViewerClick) {
                        window.__jsonViewerClick = false;
                        return;
                      }
                      if (window.__imageClick || window.__fileClick) {
                        window.__imageClick = false;
                        window.__fileClick = false;
                        return;
                      }
                      const target = params.event?.target;
                      if (
                        target?.closest(".audio-control-btn") ||
                        target?.closest(".wrapper") ||
                        target?.closest(".render-meta-copy") ||
                        target?.closest(
                          "input, textarea, select, [data-testid='text-cell-editor'], [data-raw-json-editor], .ag-popup-editor",
                        )
                      ) {
                        return;
                      }
                      if (params?.eventPath?.[0]?.localName === "input") {
                        return;
                      }
                      if (
                        params?.column?.getColId() ===
                        APP_CONSTANTS.AG_GRID_SELECTION_COLUMN
                      ) {
                        const selected = params.node.isSelected();
                        params.node.setSelected(!selected);
                        return;
                      }
                      if (versioned) {
                        // G9: open after 220 ms; a double click cancels it.
                        // Buttons inside cells (restore, source link, ⤢)
                        // act on their own.
                        if (params.event?.target?.closest?.("button")) return;
                        clearTimeout(rowOpenTimer.current);
                        const id = params.data?.row_id;
                        // A second click on the same cell within 300 ms is a
                        // double click (edit), not an open.
                        const now = Date.now();
                        const cellKey = `${id}:${params?.column?.getColId()}`;
                        if (
                          lastCellClick.current.key === cellKey &&
                          now - lastCellClick.current.at < 300
                        ) {
                          lastCellClick.current = { key: null, at: 0 };
                          return;
                        }
                        lastCellClick.current = { key: cellKey, at: now };
                        rowOpenTimer.current = setTimeout(() => {
                          if (
                            editingGuardRef.current.active ||
                            (params.api?.getEditingCells?.()?.length ?? 0) > 0
                          ) {
                            return;
                          }
                          // Arrow-key focus may already have opened it.
                          if (id && id !== openRowRef.current)
                            openRowFromGrid(id);
                        }, 220);
                        return;
                      }
                      debounceCellClick(
                        () => {
                          if (params.node.rowPinned !== "bottom") {
                            openRow(getRowId(params.data));
                          }
                        },
                        params,
                        220,
                      );
                    }}
                    getRowClass={(params) => {
                      if (!versioned) {
                        return openRowId && getRowId(params.data) === openRowId
                          ? "active-row"
                          : "";
                      }
                      const rowIdValue = params.data?.row_id;
                      const classes = [];
                      if (rowIdValue && rowIdValue === openRowId)
                        classes.push("active-row");
                      if (params.data?.__pending === "new")
                        classes.push("row-pending-new");
                      const deleted = useChangeSetStore
                        .getState()
                        .getOps(dataset)
                        .some(
                          (o) =>
                            o.op === "delete_rows" &&
                            (o.row_ids ?? []).includes(rowIdValue),
                        );
                      if (deleted) classes.push("row-pending-delete");
                      return classes.join(" ");
                    }}
                    className={`develop-data-grid ${!versioned && _viewOptions.bottomRow ? "show-bottom-row" : ""} ${versioned ? `versioned-grid density-${rowHeightFor(gridView.density) == null ? "wrap" : gridView.density}` : ""}`}
                    suppressColumnMoveAnimation={true}
                    suppressAnimationFrame={true}
                    pinnedBottomRowData={
                      !versioned && _viewOptions.bottomRow ? bottomRow : []
                    }
                    loadingOverlayComponent={CustomRowOverlay}
                    loadingOverlayComponentParams={{
                      failedToGenerateData,
                      syntheticGenerationError,
                      setOpenSummaryDrawer,
                      failureReason,
                      gridApiRef,
                      updateProcessingSyntheticData,
                    }}
                    blockLoadDebounceMillis={300}
                  />
                </>
              ) : (
                <AddRowData dataset={dataset} />
              )}
            </SingleImageViewerProvider>
          </MultiImageViewerProvider>
        </Box>
      </DataTabLayout>
      <Suspense fallback={null}>
        <EditColumnName />
        <EditColumnType />
        <RerunDependentColumns dataset={dataset} />
        <ConfirmDeleteColumn dataset={dataset} />
        <AddEvaluationFeeback />
        <ImprovePrompt />
        <DoubleClickEditCell dataset={dataset} />
        <PdfPreviewDrawer />
      </Suspense>

      {versioned && (
        <>
          <ManageSplitsDialog datasetId={dataset} />
          {assignRowId && (
            <AssignDialog
              open
              onClose={() => setAssignRowId(null)}
              datasetId={dataset}
              rowIds={[assignRowId]}
              onAssigned={() => setAssignRowId(null)}
            />
          )}
          {queueTarget && (
            <AddToQueueDialog
              anchorEl={queueTarget.anchorEl}
              onClose={() => setQueueTarget(null)}
              sourceType="dataset_row"
              sourceIds={queueTarget.rowIds}
              itemName="Row"
            />
          )}
          {sourceTrace && (
            <Suspense fallback={null}>
              <TraceDetailDrawerV2
                open
                onClose={closeSourceTrace}
                traceId={sourceTrace.traceId}
                projectId={sourceTrace.projectId}
                initialSpanId={sourceTrace.spanId}
              />
            </Suspense>
          )}
        </>
      )}
    </AudioPlaybackProvider>
  );
};

DevelopDataV2.propTypes = {
  datasetId: PropTypes.string,
  versioned: PropTypes.bool,
  viewOptions: PropTypes.shape({
    showCheckbox: PropTypes.bool,
    showDrawer: PropTypes.bool,
    bottomRow: PropTypes.bool,
  }),
};

export default DevelopDataV2;
