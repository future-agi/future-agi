import {
  formatExactMoney,
  multiplyMoneyValues,
} from "src/sections/common/format/money";
import { ROW_HEIGHT } from "src/theme/sizes";
import StatusBadge from "src/components/status-badge/StatusBadge";
import PropTypes from "prop-types";
import React, {
  useState,
  useCallback,
  useMemo,
  useRef,
  useEffect,
} from "react";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  ButtonBase,
  Chip,
  CircularProgress,
  Drawer,
  IconButton,
  InputAdornment,
  MenuItem,
  TextField,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import Iconify from "src/components/iconify";
import { useAddQueueItems } from "src/api/annotation-queues/annotation-queues";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AGGridCellDataType } from "src/utils/constant";
import { parseCellValue } from "src/utils/agUtils";
import CustomCellRender from "src/sections/common/DevelopCellRenderer/CustomCellRender";
import CustomDevelopDetailColumn from "src/sections/common/CustomDevelopDetailColumn";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import {
  DefaultFilter,
  validateFilter,
  transformFilter,
} from "src/sections/develop-detail/DataTab/DevelopFilters/common";
import { FilterButton } from "src/components/filter";
import {
  columnsToFields,
  fromPanelValue as fromFilterPanelValue,
  toPanelValue as toFilterPanelValue,
} from "src/components/filter/datasetColumnAdapter";

// Column data types the dataset rows endpoint can filter on.
const FILTERABLE_DATA_TYPES = new Set([
  "text",
  "integer",
  "float",
  "boolean",
  "datetime",
  "array",
  "audio",
]);
import { getRandomId } from "src/utils/utils";
import { isEqual } from "lodash";
import "src/sections/develop-detail/DataTab/developDataGrid.css";
import SvgColor from "src/components/svg-color";
import axios, { readQuery, endpoints } from "src/utils/axios";
import { stripUiFilterKeys } from "src/components/ComplexFilter/common";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { useTestRunsList } from "src/api/tests/testRuns";
import SingleImageViewerProvider from "src/sections/develop-detail/Common/SingleImageViewer/SingleImageViewerProvider";
import {
  getTraceListColumnDefs,
  normalizeConfigKeys,
  TRACE_DEFAULT_COLUMNS,
  generateObserveTraceFilterDefinition,
  generateSpanObserveFilterDefinition,
  SPAN_DEFAULT_COLUMNS,
  applyQuickFilters,
} from "src/sections/projects/LLMTracing/common";
import NumberQuickFilterPopover from "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover";
import DateRangePill, {
  dateFilterForOption,
} from "src/sections/projects/LLMTracing/DateRangePill";
import FilterChips from "src/sections/projects/LLMTracing/FilterChips";
import TraceFilterPanel from "src/sections/projects/LLMTracing/TraceFilterPanel";
import { apiPath } from "src/api/contracts/api-surface";
import { useDashboardFilterValues } from "src/hooks/useDashboards";
import {
  getPickerOptionLabel,
  getPickerOptionSecondaryLabel,
  getPickerOptionValue,
} from "src/sections/projects/LLMTracing/filterValuePickerUtils";
import CallLogsGrid from "src/sections/agents/CallLogs/CallLogsGrid";
import SelectAllBanner from "src/sections/projects/LLMTracing/SelectAllBanner";
import {
  formatSelectionCount,
  getListTotalState,
} from "src/sections/projects/LLMTracing/listTotalMetadata";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { useDebounce } from "src/hooks/use-debounce";
import { PROJECT_SOURCE } from "src/utils/constants";
import { apiFilterHasValue } from "src/sections/annotations/queues/utils/filter-operators";
import {
  apiFilterToPanel as apiFilterToPanelBase,
  panelFilterToApi as panelFilterToApiBase,
} from "src/sections/annotations/queues/utils/api-filter-converters";
import { SIMULATION_PERSONA_FILTER_FIELDS } from "src/sections/annotations/queues/utils/simulation-persona-filter-fields";
import {
  getSessionListColumnDef,
  defaultFilter as sessionDefaultFilterBase,
} from "src/sections/projects/SessionsView/common";
import {
  buildSessionSelectAllMeta,
  buildSessionSelectionFilters,
  buildSessionSelectorFilterFields,
  SESSION_DATE_FILTER_COLUMN,
} from "./add-items-session-utils";
import "src/styles/clean-data-table.css";
import { isPairwiseQueue } from "../constants";
import { summarizeAddResults, addResultToast } from "./add-items-results";
import AddPairDialog from "./add-pair-dialog";
import PairSelectionFooter from "./pair-selection-footer";
import { pairSourceLabel, toPairSource } from "./pair-sources";
import {
  ExactSelectorContinuationNotice,
  useExactSelectorDataSource,
} from "./exact-selector-pagination";
import {
  parseSessionSelectorPage,
  parseSpanSelectorPage,
  parseTraceSelectorPage,
  sessionSelectorMetadataFromResponse,
  sessionSelectorRowIdentity,
  sessionSelectorRowsFromResponse,
  spanSelectorMetadataFromResponse,
  spanSelectorRowIdentity,
  spanSelectorRowsFromResponse,
  traceSelectorMetadataFromResponse,
  traceSelectorRowIdentity,
  traceSelectorRowsFromResponse,
} from "./telemetry-selector-contract";
import { spanSourceIdsFromPhysicalRowIds } from "src/sections/projects/LLMTracing/spanPhysicalIdentity";
import { requestListWithLegacyAttributeKeysFallback } from "src/utils/listCursorPagination";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import ContentSkeleton from "src/components/content-skeleton";

const sourcePickerSx = (desktopBasis) => (theme) => ({
  minWidth: 540,
  flex: `0 1 ${desktopBasis}px`,
  [theme.breakpoints.down("sm")]: {
    minWidth: 0,
    width: "100%",
    flex: "0 1 100%",
    "& .MuiInputBase-root .MuiSelect-select": {
      whiteSpace: "normal",
      overflowWrap: "anywhere",
      // At most two lines, so a very long name cannot push the grid away.
      display: "-webkit-box",
      WebkitBoxOrient: "vertical",
      WebkitLineClamp: 2,
      overflow: "hidden",
    },
  },
});

const CHIP_ROLE = {
  success: "success",
  warning: "warning",
  error: "danger",
  info: "info",
  primary: "discovery",
  secondary: "discovery",
  default: "neutral",
};

const panelFilterToApi = (panel) =>
  panelFilterToApiBase(panel, { includeMeta: true });

const apiFilterToPanel = (api, propertiesById = {}) =>
  apiFilterToPanelBase(api, {
    propertiesById,
    dateFieldType: "datetime",
    formatDateValues: false,
  });

function hasAppliedAnnotatorFilter(filters) {
  return filters.some(
    (filter) => filter?.column_id === "annotator" && apiFilterHasValue(filter),
  );
}

export function SelectionCheckboxNudge({ selectionCount, isPairwise = false }) {
  if (selectionCount > 0) return null;

  return (
    <Alert
      severity="info"
      variant="outlined"
      sx={{
        mt: 2,
        "& .MuiAlert-message": {
          width: "100%",
        },
      }}
    >
      <Typography variant="body2" fontWeight={600}>
        {isPairwise
          ? "Use the checkbox column to tick the two rows to compare."
          : "Use the checkbox column to select rows before adding them to this queue."}
      </Typography>
    </Alert>
  );
}

SelectionCheckboxNudge.propTypes = {
  selectionCount: PropTypes.number.isRequired,
  isPairwise: PropTypes.bool,
};

export function buildAnnotatorFilterChipLabelMap(annotatorOptions = []) {
  const entries = annotatorOptions
    .map((option) => {
      const value = String(getPickerOptionValue(option));
      if (!value) return null;
      const label = getPickerOptionLabel(option);
      const email = getPickerOptionSecondaryLabel(option);
      return [value, email ? `${label} (${email})` : label];
    })
    .filter(Boolean);

  return entries.length > 0
    ? { annotator: Object.fromEntries(entries) }
    : undefined;
}

export function renderProjectAutocompleteOption(props, option, state) {
  const { key, ...optionProps } = props;
  return (
    <li
      {...optionProps}
      key={option?.id || key || `${option?.name || "project"}-${state.index}`}
    >
      {option?.name}
      {option?.trace_type === "experiment" && (
        <Chip label="Experiment" size="small" sx={{ ml: 1 }} />
      )}
    </li>
  );
}
// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------
const DATASET_ROWS_LIMIT = 10;
const TRACE_ROWS_LIMIT = 20;
const DEFAULT_MIN_WIDTH = 300;
const createEmptyVoiceSelectionMeta = () => ({
  isAllOnPageSelected: false,
  currentPageSize: 0,
  totalPages: 1,
  pageLimit: 25,
  totalMatching: null,
  totalMatchingIsLowerBound: false,
});

export const getSelectorPageTotalState = (metadata, loadedLowerBound) => {
  const totalState = getListTotalState(metadata);
  const normalizedLoadedLowerBound = Math.max(0, Number(loadedLowerBound) || 0);
  if (totalState.totalRowCountIsLowerBound) {
    return {
      totalRowCount: null,
      totalRowCountLowerBound: Math.max(
        totalState.totalRowCountLowerBound || 0,
        normalizedLoadedLowerBound,
      ),
      totalRowCountIsLowerBound: true,
      selectorHasMore: metadata?.has_more === true,
    };
  }

  return {
    totalRowCount: Math.max(
      totalState.totalRowCount || 0,
      normalizedLoadedLowerBound,
    ),
    totalRowCountLowerBound: null,
    totalRowCountIsLowerBound: false,
    selectorHasMore: metadata?.has_more === true,
  };
};

export const getSelectorSelectAllTotalState = (context, visibleCount = 0) => {
  const isLowerBound = context?.totalRowCountIsLowerBound === true;
  const reportedTotal = isLowerBound
    ? context?.totalRowCountLowerBound
    : context?.totalRowCount;
  const numericTotal = Number(reportedTotal);
  return {
    totalCount: Math.max(
      Number.isFinite(numericTotal) ? numericTotal : 0,
      Number(visibleCount) || 0,
    ),
    totalCountIsLowerBound: isLowerBound,
    hasMore: context?.selectorHasMore === true,
  };
};

export const shouldShowSelectorSelectAll = (selectionMeta) =>
  Boolean(
    selectionMeta &&
      (selectionMeta.totalCountIsLowerBound ||
        selectionMeta.totalCount > selectionMeta.visibleCount),
  );

export const getVoiceSelectorTotalState = (selectionMeta = {}) => {
  const visibleCount = Math.max(0, Number(selectionMeta.currentPageSize) || 0);
  const totalPages = Math.max(1, Number(selectionMeta.totalPages) || 1);
  const pageLimit = Math.max(1, Number(selectionMeta.pageLimit) || 1);
  const hasReportedTotal =
    selectionMeta.totalMatching !== null &&
    selectionMeta.totalMatching !== undefined &&
    selectionMeta.totalMatching !== "" &&
    Number.isFinite(Number(selectionMeta.totalMatching)) &&
    Number(selectionMeta.totalMatching) >= 0;
  const totalCount = Math.max(
    visibleCount,
    hasReportedTotal
      ? Number(selectionMeta.totalMatching)
      : totalPages * pageLimit,
  );
  const totalCountIsLowerBound =
    selectionMeta.totalMatchingIsLowerBound === true || !hasReportedTotal;

  return {
    totalCount,
    totalCountIsLowerBound,
    hasMore:
      totalCountIsLowerBound || totalPages > 1 || totalCount > visibleCount,
  };
};

export const getSelectorStatusState = ({
  context,
  displayedRowCount,
  lastDisplayedRowIndex,
}) => {
  const loadedRows = Math.max(0, Number(lastDisplayedRowIndex) + 1 || 0);
  if (context?.totalRowCountIsLowerBound === true) {
    return {
      loadedRows,
      totalRows: Math.max(
        loadedRows,
        Number(context?.totalRowCountLowerBound) || 0,
      ),
      totalRowsIsLowerBound: true,
    };
  }

  return {
    loadedRows,
    totalRows: Math.max(
      0,
      Number(context?.totalRowCount ?? displayedRowCount) || 0,
    ),
    totalRowsIsLowerBound: false,
  };
};

export const retryExactSelectorRead = (api) => {
  if (api?.retryServerSideLoads) {
    api.retryServerSideLoads();
    return;
  }
  api?.refreshServerSide?.({ purge: false });
};

const updateSelectorPageMetadata = (exactPage, params) => {
  const loadedLowerBound =
    (Number(params.request?.startRow) || 0) + exactPage.rows.length;
  const totalState = getSelectorPageTotalState(
    exactPage.metadata,
    loadedLowerBound,
  );
  const context = params.api.getGridOption("context") || {};
  params.api.setGridOption("context", {
    ...context,
    ...totalState,
  });
};

const DATASET_GRID_THEME_PARAMS = {
  columnBorder: true,
  headerHeight: "39px",
  wrapperBorderRadius: 4,
};
const SELECTOR_GRID_THEME_PARAMS = {
  columnBorder: false,
  headerColumnBorder: { width: 0 },
  wrapperBorder: { width: 0 },
  wrapperBorderRadius: 4,
};

const SOURCE_TYPES = [
  {
    value: "dataset_row",
    label: "From Datasets",
    description: "Choose dataset or select specific datapoints to annotate",
    icon: "/assets/icons/navbar/hugeicons.svg",
    enabled: true,
  },
  {
    value: "trace",
    label: "From Traces",
    description: "Select traces that need to be annotated",
    icon: "/assets/icons/navbar/ic_observe.svg",
    enabled: true,
  },
  {
    value: "observation_span",
    label: "From Spans",
    description: "Select individual spans to annotate",
    icon: "/assets/icons/navbar/ic_dash_tasks.svg",
    enabled: true,
  },
  {
    value: "trace_session",
    label: "From Sessions",
    description: "Select sessions that need to be annotated",
    icon: "/assets/icons/ic_chat_single.svg",

    enabled: true,
  },
  {
    value: "call_execution",
    label: "From Simulation",
    description: "Select simulated voice or chat recordings to annotate",
    icon: "/assets/icons/navbar/ic_optimize.svg",
    enabled: true,
  },
];

const SIMULATION_FILTER_CATEGORIES = [
  { key: "all", label: "All", icon: "solar:widget-4-linear" },
  { key: "system", label: "System Metrics", icon: "solar:tuning-2-linear" },
  { key: "persona", label: "Persona", icon: "solar:user-linear" },
  { key: "attribute", label: "Attributes", icon: "solar:tag-price-linear" },
  { key: "eval", label: "Evals", icon: "solar:check-circle-linear" },
];

const SIMULATION_STATIC_FILTER_FIELDS = [
  {
    id: "status",
    name: "Status",
    category: "system",
    type: "categorical",
    choices: ["completed", "failed", "in_progress", "pending", "cancelled"],
  },
  ...SIMULATION_PERSONA_FILTER_FIELDS,
  {
    id: "agent_definition",
    name: "Agent Definition",
    category: "system",
    type: "text",
  },
  {
    id: "call_type",
    name: "Call Type",
    category: "system",
    type: "categorical",
    choices: ["voice", "text", "inbound", "outbound"],
  },
  {
    id: "simulation_call_type",
    name: "Simulation Call Type",
    category: "system",
    type: "text",
  },
  {
    id: "duration_seconds",
    name: "Duration",
    category: "system",
    type: "number",
  },
  {
    id: "avg_agent_latency_ms",
    name: "Latency",
    category: "system",
    type: "number",
  },
  {
    id: "cost_cents",
    name: "Cost",
    category: "system",
    type: "number",
  },
  {
    id: "overall_score",
    name: "Overall Score",
    category: "system",
    type: "number",
  },
  {
    id: "created_at",
    name: "Created At",
    category: "system",
    type: "date",
  },
];

function simulationFilterTypeFromColumn(col) {
  const rawType = String(
    col?.data_type ||
      col?.dataType ||
      col?.output_type ||
      col?.outputType ||
      col?.eval_config?.output_type ||
      col?.eval_config?.outputType ||
      "",
  ).toLowerCase();

  if (
    ["integer", "float", "number", "numeric", "decimal", "score"].some(
      (token) => rawType.includes(token),
    )
  ) {
    return "number";
  }
  if (rawType.includes("bool")) {
    return "boolean";
  }
  if (rawType.includes("date") || rawType.includes("time")) {
    return "datetime";
  }
  return "text";
}

function buildDynamicSimulationFilterField(col) {
  if (!col?.id) return null;

  const normalizedColumnId = normalizeSimulationColumnId(col.id);
  if (SIMULATION_HIDDEN_COLUMN_IDS.has(normalizedColumnId)) return null;

  if (col.type === "scenario_dataset_column") {
    return {
      id: col.id,
      name: col.column_name || col.name || col.id,
      category: "attribute",
      type: simulationFilterTypeFromColumn(col),
    };
  }

  if (col.type === "evaluation" || col.type === "tool_evaluation") {
    return {
      id: col.id,
      name: col.column_name || col.name || col.id,
      category: "eval",
      type: simulationFilterTypeFromColumn(col),
    };
  }

  return null;
}

// eslint-disable-next-line react-refresh/only-export-components
export function buildSimulationSelectorFilterFields(columnOrder = []) {
  const fieldsById = new Map(
    SIMULATION_STATIC_FILTER_FIELDS.map((field) => [field.id, field]),
  );

  columnOrder.forEach((col) => {
    const field = buildDynamicSimulationFilterField(col);
    if (field && !fieldsById.has(field.id)) {
      fieldsById.set(field.id, field);
    }
  });

  return Array.from(fieldsById.values());
}

// ---------------------------------------------------------------------------
// Fetch all row IDs from a dataset (paginating through all pages)
// ---------------------------------------------------------------------------
// The most rows the dataset table answers in one page. It cuts a larger
// request, so the page count follows the server's `has_more`.
export const DATASET_ENUMERATION_PAGE_SIZE = 500;
export const DATASET_ENUMERATION_MAX_ROWS = 50_000;
const DATASET_ENUMERATION_MAX_PAGES = 1_000;

export const assertExactEnumerationComplete = ({ hasMore, sourceLabel }) => {
  if (!hasMore) return;
  throw new Error(
    `All matching ${sourceLabel} could not be resolved safely. Narrow the filters and retry.`,
  );
};

const parseDatasetEnumerationPage = (response) => {
  // Only what the enumeration needs is checked. The generated schema of the
  // whole answer also refuses values the server does send, such as the null
  // `failure_reason` of every dataset that has not failed.
  const { status, result } = response?.data ?? {};
  if (status !== true || !Array.isArray(result?.table)) {
    throw new Error("Could not read the rows of this dataset. Try again.");
  }
  const metadata = result.metadata ?? {};
  if (!Number.isInteger(metadata.total_rows) || metadata.total_rows < 0) {
    throw new Error("Could not count the rows of this dataset. Try again.");
  }
  if (
    typeof metadata.has_more !== "boolean" ||
    !Number.isInteger(metadata.page_size) ||
    metadata.page_size <= 0
  ) {
    throw new Error("Dataset list response is missing pagination metadata");
  }
  const nextPageIndex = Number.isInteger(metadata.next_page_index)
    ? metadata.next_page_index
    : null;
  return {
    rows: result.table,
    totalRows: metadata.total_rows,
    pageSize: metadata.page_size,
    hasMore: metadata.has_more,
    nextPageIndex,
  };
};

export async function fetchAllDatasetRowIds(
  queryClient,
  datasetId,
  excludedIds,
  filters,
  search,
) {
  const validFilters = (filters || [])
    .filter(validateFilter)
    .map(transformFilter);
  const allIds = new Set();
  const seenRowIds = new Set();
  let page = 0;
  let pagesFetched = 0;
  let hasMore = true;
  let expectedTotalRows = null;

  while (hasMore && pagesFetched < DATASET_ENUMERATION_MAX_PAGES) {
    const baseOptions = getDatasetQueryOptions(
      datasetId,
      page,
      validFilters,
      [],
      search || "",
      {
        enabled: true,
        staleTime: 0,
        pageSize: DATASET_ENUMERATION_PAGE_SIZE,
      },
    );
    const queryOptions = {
      ...baseOptions,
      queryKey: [
        ...baseOptions.queryKey,
        "enumerate",
        DATASET_ENUMERATION_PAGE_SIZE,
      ],
    };
    const data = await queryClient.fetchQuery(queryOptions);
    const {
      rows,
      totalRows,
      pageSize,
      hasMore: pageHasMore,
      nextPageIndex,
    } = parseDatasetEnumerationPage(data);

    if (expectedTotalRows === null) {
      expectedTotalRows = totalRows;
      // Too many rows: say so now, not after every page.
      if (expectedTotalRows > DATASET_ENUMERATION_MAX_ROWS) {
        assertExactEnumerationComplete({
          hasMore: true,
          sourceLabel: "dataset rows",
        });
      }
    } else if (totalRows !== expectedTotalRows) {
      assertExactEnumerationComplete({
        hasMore: true,
        sourceLabel: "dataset rows",
      });
    }

    if (pageHasMore && rows.length === 0) {
      throw new Error("Dataset list pagination did not make progress");
    }
    if (pageHasMore && rows.length < pageSize) {
      assertExactEnumerationComplete({
        hasMore: true,
        sourceLabel: "dataset rows",
      });
    }

    rows.forEach((row) => {
      if (typeof row?.row_id !== "string" || row.row_id.length === 0) {
        throw new Error("Dataset list returned a row without an identity");
      }
      seenRowIds.add(row.row_id);
      if (!excludedIds.has(row.row_id)) {
        allIds.add(row.row_id);
      }
    });

    pagesFetched += 1;
    hasMore = pageHasMore;
    if (hasMore) {
      const nextPage = nextPageIndex !== null ? nextPageIndex : page + 1;
      if (nextPage <= page) {
        throw new Error("Dataset list pagination did not make progress");
      }
      page = nextPage;
    }
  }

  assertExactEnumerationComplete({ hasMore, sourceLabel: "dataset rows" });
  if (expectedTotalRows !== null && seenRowIds.size !== expectedTotalRows) {
    assertExactEnumerationComplete({
      hasMore: true,
      sourceLabel: "dataset rows",
    });
  }
  return Array.from(allIds);
}

const SPAN_ROWS_LIMIT = 20;

// ---------------------------------------------------------------------------
// Main component – Drawer-based
// ---------------------------------------------------------------------------
export default function AddItemsDialog({ open, onClose, queueId, queue }) {
  const [sourceType, setSourceType] = useState(null);
  // Selection can be in two modes:
  // 'manual' – individual IDs tracked in selectedIds
  // 'selectAll' – all rows selected, minus excludedIds tracked in selectAllInfo
  const [selectionMode, setSelectionMode] = useState("manual");
  const [selectedIds, setSelectedIds] = useState(new Set());
  const [selectAllInfo, setSelectAllInfo] = useState(null);
  const datasetSelectionRevision = useRef(0);
  // Voice/simulator projects need the voice filter namespace when resolving
  // all-matching trace selections on the backend.
  const [isVoiceTraceSelection, setIsVoiceTraceSelection] = useState(false);
  const [isResolving, setIsResolving] = useState(false);
  // Active telemetry picker project — scopes source resolution in the
  // add-items request.
  const [selectedProjectId, setSelectedProjectId] = useState(null);
  const { mutate: addItems, isPending } = useAddQueueItems();
  const queryClient = useQueryClient();
  const isDefaultQueue = !!queue?.is_default;
  // A pairwise queue takes the same rows two by two. The first one can be kept
  // as A, so that B may come from another dataset, project or run.
  const isPairwise = isPairwiseQueue(queue);
  const [keptPairSource, setKeptPairSource] = useState(null);
  const [pairByIdOpen, setPairByIdOpen] = useState(false);

  const selectionCountIsLowerBound =
    selectionMode === "selectAll" &&
    selectAllInfo?.totalCountIsLowerBound === true;
  const selectionCount =
    selectionMode === "selectAll" && selectAllInfo
      ? Math.max(selectAllInfo.totalCount - selectAllInfo.excludedIds.size, 0)
      : selectedIds.size;
  const selectionCountLabel = formatSelectionCount({
    count: selectionCount,
    isLowerBound: selectionCountIsLowerBound,
  });

  const handleSetSelection = useCallback((ids) => {
    setSelectionMode("manual");
    setSelectedIds(new Set(ids));
  }, []);

  const handleSelectAll = useCallback((info) => {
    setSelectionMode("selectAll");
    setSelectAllInfo(info);
  }, []);

  const resetSelection = useCallback(() => {
    datasetSelectionRevision.current += 1;
    setSelectionMode("manual");
    setSelectedIds(new Set());
    setSelectAllInfo(null);
    setIsVoiceTraceSelection(false);
    setSelectedProjectId(null);
  }, []);

  const handleSubmit = async () => {
    const selectionRevision = datasetSelectionRevision.current;
    try {
      // Filter-mode selectAll for trace/span/session/call_execution:
      // let the backend resolve the full match set server-side (one POST,
      // no client-side pagination, no 500-item batching). Dataset rows
      // are not covered by the Phase 1-9 resolvers, so they keep the
      // enumerated path.
      const isBackendFilterMode =
        selectionMode === "selectAll" &&
        selectAllInfo &&
        (sourceType === "trace" ||
          sourceType === "observation_span" ||
          sourceType === "trace_session" ||
          sourceType === "call_execution");

      if (isBackendFilterMode) {
        const excludedIds =
          sourceType === "observation_span"
            ? spanSourceIdsFromPhysicalRowIds(
                Array.from(selectAllInfo.excludedIds || []),
              )
            : Array.from(selectAllInfo.excludedIds || []);
        addItems(
          {
            queueId,
            selection: {
              mode: "filter",
              source_type: sourceType,
              project_id: selectAllInfo.projectId,
              filter: selectAllInfo.filters || [],
              exclude_ids: excludedIds,
              ...(sourceType === "trace" && isVoiceTraceSelection
                ? { is_voice_call: true }
                : {}),
            },
          },
          {
            onSuccess: (resp) => {
              const summary = summarizeAddResults([resp]);
              const { message, variant } = addResultToast(summary);
              enqueueSnackbar(message, { variant });
              // Nothing was added: keep the drawer and the selection so the
              // user can read why and change it.
              if (summary.added === 0) return;
              resetSelection();
              setSourceType(null);
              onClose();
            },
          },
        );
        return;
      }

      let itemsToAdd;
      if (selectionMode === "selectAll" && selectAllInfo) {
        // Every telemetry source was handled by backend filter mode above.
        // Dataset rows still need client-side enumeration; that enumerator
        // fails closed if it cannot prove it reached the terminal page.
        if (sourceType !== "dataset_row") {
          throw new Error("This selection cannot be resolved exactly");
        }
        setIsResolving(true);
        try {
          const allIds = await fetchAllDatasetRowIds(
            queryClient,
            selectAllInfo.datasetId,
            selectAllInfo.excludedIds,
            selectAllInfo.filters,
            selectAllInfo.search,
          );
          // The picker may have changed while enumeration was in flight.
          if (datasetSelectionRevision.current !== selectionRevision) return;
          itemsToAdd = allIds.map((id) => ({
            source_type: "dataset_row",
            source_id: id,
          }));
        } finally {
          setIsResolving(false);
        }
      } else {
        let ids = Array.from(selectedIds);

        if (sourceType === "observation_span") {
          ids = spanSourceIdsFromPhysicalRowIds(ids);
        }

        // Keep trace identity in both selection modes so queue deduplication
        // uses the same FK. Trace tasks already render their root span; that
        // presentation choice must not turn them into independent span tasks.
        itemsToAdd = ids.map((id) => ({
          source_type: sourceType,
          source_id: id,
        }));
      }

      // The project these items belong to — the dialog is project-scoped, so the
      // server can scope its source-resolution reads to one tenant (fast) instead of
      // scanning the whole ClickHouse table. Mirrors the filter-mode payload.
      const enumeratedProjectId =
        selectionMode === "selectAll" && selectAllInfo
          ? selectAllInfo.projectId
          : selectedProjectId;

      // Batch enumerated payloads into chunks of 500
      const BATCH_SIZE = 500;
      const totalCount = itemsToAdd.length;
      if (totalCount > BATCH_SIZE) {
        const responses = [];
        for (let i = 0; i < totalCount; i += BATCH_SIZE) {
          // A completed batch must not send more rows from an invalidated scope.
          if (
            sourceType === "dataset_row" &&
            datasetSelectionRevision.current !== selectionRevision
          )
            return;
          const batch = itemsToAdd.slice(i, i + BATCH_SIZE);
          const resp = await new Promise((resolve, reject) => {
            addItems(
              { queueId, items: batch, project_id: enumeratedProjectId },
              { onSuccess: resolve, onError: reject },
            );
          });
          responses.push(resp);
        }
        // The last batch may have finished after the picker changed, too.
        if (
          sourceType === "dataset_row" &&
          datasetSelectionRevision.current !== selectionRevision
        )
          return;
        const summary = summarizeAddResults(responses);
        const { message, variant } = addResultToast(summary);
        enqueueSnackbar(message, { variant });
        if (summary.added === 0) return;
        resetSelection();
        setSourceType(null);
        onClose();
      } else {
        if (
          sourceType === "dataset_row" &&
          datasetSelectionRevision.current !== selectionRevision
        )
          return;
        addItems(
          { queueId, items: itemsToAdd, project_id: enumeratedProjectId },
          {
            onSuccess: (resp) => {
              if (
                sourceType === "dataset_row" &&
                datasetSelectionRevision.current !== selectionRevision
              )
                return;
              const summary = summarizeAddResults([resp]);
              const { message, variant } = addResultToast(summary);
              enqueueSnackbar(message, { variant });
              if (summary.added === 0) return;
              resetSelection();
              setSourceType(null);
              onClose();
            },
          },
        );
      }
    } catch (err) {
      enqueueSnackbar(
        err?.message || "Failed to add items. Please try again.",
        { variant: "error" },
      );
    }
  };

  const handleBack = () => {
    setSourceType(null);
    resetSelection();
  };

  const handleClose = () => {
    setSourceType(null);
    resetSelection();
    setKeptPairSource(null);
    setPairByIdOpen(false);
    onClose();
  };

  const tickedPairSources = () => {
    let sourceIds = Array.from(selectedIds);
    if (sourceType === "observation_span") {
      try {
        sourceIds = spanSourceIdsFromPhysicalRowIds(sourceIds);
      } catch (error) {
        // Two ticked rows that the server could not tell apart.
        return { sources: [], problem: error.message };
      }
    }
    return {
      sources: sourceIds.map((sourceId) =>
        toPairSource({ sourceType, sourceId, projectId: selectedProjectId }),
      ),
    };
  };

  const sourceLabel =
    {
      dataset_row: "Choose from dataset",
      trace: "Choose from traces",
      observation_span: "Choose from spans",
      trace_session: "Choose from sessions",
      call_execution: "Choose from simulation",
    }[sourceType] || "Choose items";
  const sourceSubtitle =
    {
      dataset_row: "Choose a dataset to add datapoints from",
      trace: "Choose a project to add traces from",
      observation_span: "Choose a project to add spans from",
      trace_session: "Choose a project to add sessions from",
      call_execution: "Choose a test and execution run to add calls from",
    }[sourceType] || "";

  const covered = useDrawerCovered(open);

  return (
    <Drawer
      sx={coveredDrawerSx(covered)}
      anchor="right"
      open={open}
      onClose={handleClose}
      PaperProps={{
        sx: {
          width: { xs: "100%", md: "calc(100% - 178px)" },
          height: "100vh",
          display: "flex",
          flexDirection: "column",
          borderRadius: "0 !important",
        },
      }}
    >
      {/* Source type selection (step 1) */}
      {!sourceType && (
        <SourceTypeSelection
          onClose={handleClose}
          onSelect={setSourceType}
          isDefaultQueue={isDefaultQueue}
          isPairwise={isPairwise}
          keptPairSource={keptPairSource}
          onAddPairById={() => setPairByIdOpen(true)}
        />
      )}
      {pairByIdOpen && (
        <AddPairDialog
          queueId={queueId}
          queue={queue}
          onAdded={handleClose}
          onClose={() => setPairByIdOpen(false)}
        />
      )}

      {/* Dataset / Trace selection (step 2) */}
      {sourceType && (
        <Box
          sx={{
            flex: 1,
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
          }}
        >
          {/* Header */}
          <Box
            sx={{
              px: 3,
              py: 2,
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 1.5,
              flexWrap: "wrap",
              borderBottom: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                minWidth: 0,
                flex: "1 1 280px",
              }}
            >
              <IconButton
                size="small"
                aria-label="Back to sources"
                onClick={handleBack}
              >
                <Iconify icon="solar:alt-arrow-left-linear" width={18} />
              </IconButton>
              <Box sx={{ minWidth: 0 }}>
                <Typography variant="h6" noWrap sx={{ minWidth: 0 }}>
                  {sourceLabel}
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  {sourceSubtitle}
                </Typography>
              </Box>
            </Box>
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              <IconButton aria-label="Close" onClick={handleClose}>
                <Iconify icon="solar:close-linear" width={18} />
              </IconButton>
            </Box>
          </Box>

          {/* Content */}
          <Box
            sx={{
              flex: 1,
              overflow: "hidden",
              display: "flex",
              flexDirection: "column",
              px: 3,
            }}
          >
            {isDefaultQueue && (
              <Alert severity="info" variant="outlined" sx={{ mt: 2 }}>
                This is a default queue. Direct annotations still land here
                automatically, and you can add items from any selected source.
              </Alert>
            )}
            <SelectionCheckboxNudge
              selectionCount={selectionCount}
              isPairwise={isPairwise}
            />
            {sourceType === "dataset_row" && (
              <DatasetRowSelector
                onSetSelection={handleSetSelection}
                onSelectAll={handleSelectAll}
                onResetSelection={resetSelection}
              />
            )}
            {sourceType === "trace" && (
              <TraceSelector
                onSetSelection={handleSetSelection}
                onSelectAll={handleSelectAll}
                onVoiceProjectChange={setIsVoiceTraceSelection}
                onProjectChange={setSelectedProjectId}
              />
            )}
            {sourceType === "observation_span" && (
              <SpanSelector
                onSetSelection={handleSetSelection}
                onSelectAll={handleSelectAll}
                onProjectChange={setSelectedProjectId}
              />
            )}
            {sourceType === "trace_session" && (
              <SessionSelector
                onSetSelection={handleSetSelection}
                onSelectAll={handleSelectAll}
                onProjectChange={setSelectedProjectId}
              />
            )}
            {sourceType === "call_execution" && (
              <SimulationSelector onSetSelection={handleSetSelection} />
            )}
          </Box>

          {/* Footer with actions */}
          <Box
            sx={{
              px: 3,
              py: 1.5,
              borderTop: "1px solid",
              borderColor: "divider",
              display: "flex",
              alignItems: "center",
              gap: 1.5,
              flexWrap: "wrap",
              flexShrink: 0,
            }}
          >
            {isPairwise ? (
              <PairSelectionFooter
                queueId={queueId}
                {...tickedPairSources()}
                selectedAll={selectionMode === "selectAll"}
                keptSource={keptPairSource}
                onKeepSource={setKeptPairSource}
                onAdded={handleClose}
                onCancel={handleClose}
              />
            ) : (
              <>
                <Typography
                  variant="caption"
                  color="text.secondary"
                  sx={{ flex: "1 1 220px", minWidth: 0 }}
                >
                  {selectionCount === 0
                    ? "No rows selected"
                    : `${selectionCountLabel} selected`}
                </Typography>
                <Button
                  variant="outlined"
                  color="primary"
                  onClick={handleClose}
                  disabled={isPending || isResolving}
                  sx={{ minWidth: 140, flexShrink: 0 }}
                >
                  Cancel
                </Button>
                <Button
                  variant="contained"
                  color="primary"
                  onClick={handleSubmit}
                  disabled={selectionCount === 0 || isPending || isResolving}
                  startIcon={
                    isPending || isResolving ? (
                      <CircularProgress size={16} />
                    ) : undefined
                  }
                  sx={{ minWidth: 140, flexShrink: 0 }}
                >
                  {selectionCount > 0
                    ? `(${selectionCountLabel}) Add to queue`
                    : "Add to queue"}
                </Button>
              </>
            )}
          </Box>
        </Box>
      )}
    </Drawer>
  );
}

AddItemsDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  queueId: PropTypes.string.isRequired,
  queue: PropTypes.object,
};

// ---------------------------------------------------------------------------
// Source Type Selection (Step 1)
// ---------------------------------------------------------------------------
function SourceTypeSelection({
  onSelect,
  onClose,
  isDefaultQueue,
  isPairwise,
  keptPairSource,
  onAddPairById,
}) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", flex: 1 }}>
      <Box
        sx={{
          display: "flex",
          justifyContent: "flex-end",
          p: 2,
          flexShrink: 0,
        }}
      >
        <IconButton
          aria-label="Close"
          onClick={onClose}
          sx={{
            color: "text.primary",
          }}
          size="small"
        >
          <SvgColor
            sx={{
              height: "22px",
              width: "22px",
            }}
            src="/assets/icons/ic_close.svg"
          />
        </IconButton>
      </Box>
      <Box
        sx={{
          flex: 1,
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          p: 4,
        }}
      >
        <Typography variant="h5" sx={{ mb: 1 }}>
          {isPairwise ? "Add a pair to this queue" : "Add items to this queue"}
        </Typography>
        <Typography
          variant="body2"
          color="text.secondary"
          sx={{ mb: 4, textAlign: "center" }}
        >
          {isPairwise
            ? "Pick where the two sources come from: datasets, traces, spans, sessions or simulations. People compare them as A and B."
            : "Pick where items come from: datasets, traces, spans, sessions or simulations. Items you add wait here for people to annotate."}{" "}
          <Typography
            component="a"
            variant="body2"
            href="https://docs.futureagi.com/docs/annotations"
            target="_blank"
            rel="noopener noreferrer"
            sx={{ color: "primary.main" }}
          >
            Read the docs
          </Typography>
        </Typography>
        {isDefaultQueue && (
          <Alert
            severity="info"
            variant="outlined"
            sx={{ width: "100%", maxWidth: 560, mb: 2 }}
          >
            This default queue auto-receives direct annotations for its default
            source, but you can add items from any source here.
          </Alert>
        )}
        {keptPairSource && (
          <Alert
            severity="info"
            variant="outlined"
            sx={{ width: "100%", maxWidth: 560, mb: 2 }}
          >
            A is {pairSourceLabel(keptPairSource)}. Pick where B comes from.
          </Alert>
        )}

        <Box
          sx={{
            width: "100%",
            maxWidth: 560,
            display: "flex",
            flexDirection: "column",
            gap: 1.5,
          }}
        >
          {/* L7b absent-sweep: only sources that work are listed. */}
          {SOURCE_TYPES.filter((src) => src.enabled).map((src) => (
            <ButtonBase
              key={src.value}
              type="button"
              onClick={src.enabled ? () => onSelect(src.value) : undefined}
              sx={(theme) => ({
                width: "100%",
                justifyContent: "flex-start",
                textAlign: "left",
                border: "1px solid",
                borderColor: "border.default",
                borderRadius: "8px",
                px: 1.5,
                py: 1,
                display: "flex",
                alignItems: "center",
                gap: 1.5,
                cursor: src.enabled ? "pointer" : "not-allowed",
                opacity: src.enabled ? 1 : 0.9,
                transition: "all 0.15s",
                "&:hover": src.enabled
                  ? { borderColor: "primary.main", bgcolor: "action.hover" }
                  : {},
                "&.Mui-focusVisible": {
                  outline: `2px solid ${theme.palette.border.focus}`,
                  outlineOffset: -2,
                },
              })}
            >
              <Box
                component="span"
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  width: 28,
                  height: 28,
                  borderRadius: "6px",
                  bgcolor: "action.hover",
                  color: "primary.main",
                }}
              >
                {src.icon.startsWith("/") ? (
                  <SvgColor
                    src={src.icon}
                    sx={{
                      width: 14,
                      height: 14,
                      color: "primary.main",
                    }}
                  />
                ) : (
                  <Iconify icon={src.icon} width={14} color="primary.main" />
                )}
              </Box>
              <Box component="span" sx={{ flex: 1 }}>
                <Typography
                  component="span"
                  sx={{ display: "block", fontSize: 11, fontWeight: 600 }}
                >
                  {src.label}
                </Typography>
                <Typography variant="caption" color="text.tertiary">
                  {src.description}
                </Typography>
              </Box>
              {src.enabled && (
                <Iconify
                  icon="solar:alt-arrow-right-linear"
                  width={18}
                  sx={{ color: "text.secondary" }}
                />
              )}
            </ButtonBase>
          ))}
          {isPairwise && !keptPairSource && (
            <Button onClick={onAddPairById} sx={{ alignSelf: "center" }}>
              Enter two IDs instead
            </Button>
          )}
        </Box>
      </Box>
    </Box>
  );
}

SourceTypeSelection.propTypes = {
  onSelect: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  isDefaultQueue: PropTypes.bool,
  isPairwise: PropTypes.bool,
  keptPairSource: PropTypes.object,
  onAddPairById: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Build read-only column defs that match the dataset view exactly
// ---------------------------------------------------------------------------
export function buildReadOnlyColumnDefs(columnConfig) {
  return columnConfig
    .filter((col) => col.is_visible !== false)
    .map((col) => {
      const colDataType = col.data_type;
      const colIsFrozen = col.is_frozen;
      const colOriginType = col.origin_type;
      const enrichedCol = {
        ...col,
        dataType: colDataType,
        originType: colOriginType,
        isFrozen: colIsFrozen,
        isHoverButtonVisible: false,
      };
      return {
        field: col.id,
        headerName: col.name,
        minWidth: DEFAULT_MIN_WIDTH,
        resizable: true,
        sortable: true,
        editable: false,
        cellDataType: AGGridCellDataType[colDataType],
        dataType: colDataType,
        pinned: colIsFrozen,
        originType: colOriginType,
        hide: false,
        headerComponent: CustomDevelopDetailColumn,
        headerComponentParams: { col: enrichedCol, readOnly: true },
        cellRenderer: CustomCellRender,
        cellRendererParams: { editable: false },
        cellStyle: {
          padding: 0,
          height: "100%",
          display: "flex",
          flex: 1,
          flexDirection: "column",
        },
        col: enrichedCol,
        valueGetter: (params) => {
          const cellValue = params.data?.[col.id]?.cell_value;
          return parseCellValue(cellValue, AGGridCellDataType[colDataType]);
        },
      };
    });
}

// ---------------------------------------------------------------------------
// Server-side datasource for dataset grid (read-only, with filters)
// ---------------------------------------------------------------------------
function createDataSource(queryClient, datasetId, filtersRef, searchRef) {
  return {
    getRows: async (params) => {
      const { request } = params;
      const pageNumber = Math.floor(request.startRow / DATASET_ROWS_LIMIT);
      const sort = request?.sortModel?.map(({ colId, sort: dir }) => ({
        columnId: colId,
        type: dir === "asc" ? "ascending" : "descending",
      }));

      // Use filters from ref (set by DevelopFilterBox or our own filter state)
      const filters = filtersRef.current || [];
      const validFilters = filters.filter(validateFilter).map(transformFilter);
      const search = searchRef.current || "";

      try {
        const queryOptions = getDatasetQueryOptions(
          datasetId,
          pageNumber,
          validFilters,
          sort,
          search,
          { enabled: true, staleTime: 0, pageSize: DATASET_ROWS_LIMIT },
        );
        const data = await queryClient.fetchQuery({ ...queryOptions });
        const rows = data?.data?.result?.table ?? [];
        const totalRows = data?.data?.result?.metadata?.total_rows ?? 0;

        params.api.setGridOption("context", {
          totalRowCount: totalRows,
        });

        params.success({
          rowData: rows,
          rowCount: totalRows,
        });
      } catch {
        params.fail();
      }
    },
  };
}

// ---------------------------------------------------------------------------
// Status bar component
// ---------------------------------------------------------------------------
function StatusBar({ api }) {
  const [loadedRows, setLoadedRows] = useState(0);
  const [totalRows, setTotalRows] = useState(0);
  const [totalRowsIsLowerBound, setTotalRowsIsLowerBound] = useState(false);

  useEffect(() => {
    if (!api) return;
    const updateCounts = () => {
      const context = api.getGridOption?.("context");
      const nextState = getSelectorStatusState({
        context,
        displayedRowCount: api.getDisplayedRowCount(),
        lastDisplayedRowIndex: api.getLastDisplayedRowIndex(),
      });
      setTotalRows(nextState.totalRows);
      setLoadedRows(nextState.loadedRows);
      setTotalRowsIsLowerBound(nextState.totalRowsIsLowerBound);
    };
    updateCounts();
    const events = ["modelUpdated", "viewportChanged", "firstDataRendered"];
    events.forEach((e) => api.addEventListener(e, updateCounts));
    return () => {
      if (!api.isDestroyed()) {
        events.forEach((e) => api.removeEventListener(e, updateCounts));
      }
    };
  }, [api]);

  return (
    <Box sx={{ px: 2, py: 1, fontSize: 11, color: "text.secondary" }}>
      Showing Rows: {loadedRows} /{" "}
      {totalRowsIsLowerBound ? "Matching Rows: at least" : "Total Rows:"}{" "}
      {totalRows}
    </Box>
  );
}

StatusBar.propTypes = {
  api: PropTypes.object,
};

export function ExactSelectorReadFailureNotice({ failed, onRetry }) {
  if (!failed) return null;

  return (
    <Alert
      severity="warning"
      role="status"
      action={
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onRetry}
        >
          Retry
        </Button>
      }
    >
      Rows are temporarily unavailable.
    </Alert>
  );
}

ExactSelectorReadFailureNotice.propTypes = {
  failed: PropTypes.bool,
  onRetry: PropTypes.func.isRequired,
};

function FieldLoadingAdornment({ loading }) {
  if (!loading) return null;
  return (
    <InputAdornment position="end" sx={{ mr: 2 }}>
      <CircularProgress size={16} thickness={4} />
    </InputAdornment>
  );
}

FieldLoadingAdornment.propTypes = {
  loading: PropTypes.bool,
};

function SelectorEmptyState({
  loading,
  title,
  description,
  requiredLabel,
  loadingLabel,
}) {
  return (
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        textAlign: "center",
        color: "text.secondary",
        px: 2,
      }}
    >
      {loading ? (
        <ContentSkeleton variant="panel" />
      ) : (
        <Box
          sx={{
            width: 40,
            height: 40,
            borderRadius: 1,
            border: "1px solid",
            borderColor: "divider",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            mb: 1.5,
            color: "text.secondary",
          }}
        >
          <Typography component="span" color="error.main" fontWeight={600}>
            *
          </Typography>
        </Box>
      )}
      <Typography variant="h6" color="text.primary" sx={{ mb: 0.75 }}>
        {loading ? loadingLabel || title : title}
      </Typography>
      <Typography variant="body2" sx={{ maxWidth: 420 }}>
        {description}
      </Typography>
      {!loading && requiredLabel && (
        <Typography variant="caption" sx={{ mt: 1.25 }}>
          Please select{" "}
          <Box component="span" sx={{ fontWeight: 600, color: "text.primary" }}>
            {requiredLabel}
          </Box>{" "}
          to move forward.
        </Typography>
      )}
    </Box>
  );
}

SelectorEmptyState.propTypes = {
  loading: PropTypes.bool,
  title: PropTypes.string.isRequired,
  description: PropTypes.string.isRequired,
  requiredLabel: PropTypes.string,
  loadingLabel: PropTypes.string,
};

// ---------------------------------------------------------------------------
// Dataset Row Selector – Same AG Grid as dataset view
// ---------------------------------------------------------------------------
export function DatasetRowSelector({
  onSetSelection,
  onSelectAll,
  onResetSelection,
}) {
  const [datasetId, setDatasetId] = useState("");
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebounce(search.trim(), 300);
  const [gridApi, setGridApi] = useState(null);
  const [filterOpen, setFilterOpen] = useState(false);
  const [filters, setFiltersState] = useState([
    { ...DefaultFilter, id: getRandomId() },
  ]);
  const gridRef = useRef(null);
  const agTheme = useAgThemeWith(DATASET_GRID_THEME_PARAMS);
  const queryClient = useQueryClient();
  const filtersRef = useRef([]);
  const searchRef = useRef("");

  const resetQuerySelection = useCallback(() => {
    // Do not rely on a later grid callback: the grid can unmount while the
    // next dataset's schema loads, but the footer belongs to the parent.
    gridApi?.deselectAll?.();
    if (onResetSelection) {
      onResetSelection();
    } else {
      onSetSelection([]);
    }
  }, [gridApi, onResetSelection, onSetSelection]);

  const {
    data: datasets,
    isLoading: isDatasetsLoading,
    isFetching: isDatasetsFetching,
  } = useQuery({
    queryKey: ["datasets-list-simple"],
    queryFn: () =>
      axios.get(apiPath("/model-hub/develops/get-datasets-names/")),
    select: (d) => d.data?.result?.datasets || [],
    staleTime: 1000 * 60 * 5,
  });

  // Get column config from page 0
  const {
    data: tableData,
    isLoading: isTableLoading,
    isFetching: isTableFetching,
  } = useQuery(
    getDatasetQueryOptions(datasetId, 0, [], [], "", {
      enabled: !!datasetId,
      staleTime: Infinity,
    }),
  );

  const columnConfig = useMemo(
    () => tableData?.data?.result?.column_config ?? [],
    [tableData],
  );

  const columnDefs = useMemo(
    () => buildReadOnlyColumnDefs(columnConfig),
    [columnConfig],
  );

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
    }),
    [],
  );

  const selectionColumnDef = useMemo(
    () => ({ pinned: true, lockPinned: true }),
    [],
  );

  const onGridReady = useCallback(
    (params) => {
      setGridApi(params.api);
      if (datasetId) {
        const ds = createDataSource(
          queryClient,
          datasetId,
          filtersRef,
          searchRef,
        );
        params.api.setGridOption("serverSideDatasource", ds);
      }
    },
    [datasetId, queryClient],
  );

  // Refresh datasource when dataset changes
  useEffect(() => {
    if (gridApi && datasetId) {
      const ds = createDataSource(
        queryClient,
        datasetId,
        filtersRef,
        searchRef,
      );
      gridApi.setGridOption("serverSideDatasource", ds);
    }
  }, [datasetId, gridApi, queryClient]);

  const applyDatasetSearch = useCallback(
    (nextSearch) => {
      const normalizedSearch = nextSearch.trim();
      // Ignore the previous debounced value after typing or switching datasets.
      if (normalizedSearch !== search.trim()) return;
      if (normalizedSearch === searchRef.current) return;
      resetQuerySelection();
      searchRef.current = normalizedSearch;
      if (!gridApi || !datasetId) return;
      const ds = createDataSource(
        queryClient,
        datasetId,
        filtersRef,
        searchRef,
      );
      gridApi.setGridOption("serverSideDatasource", ds);
    },
    [gridApi, datasetId, queryClient, resetQuerySelection, search],
  );

  useEffect(() => {
    applyDatasetSearch(debouncedSearch);
  }, [applyDatasetSearch, debouncedSearch]);

  const handleSearchChange = (event) => {
    const nextSearch = event.target.value;
    if (nextSearch.trim() !== search.trim()) resetQuerySelection();
    setSearch(nextSearch);
  };

  const handleSearchKeyDown = useCallback(
    (e) => {
      if (e.key !== "Enter") return;
      e.preventDefault();
      applyDatasetSearch(search);
    },
    [applyDatasetSearch, search],
  );

  // Handle row selection — detect select-all via getServerSideSelectionState
  const onSelectionChanged = useCallback(
    (event) => {
      // Rows still belong to the applied search until the debounce completes.
      if (search.trim() !== searchRef.current) return;
      const api = event.api;
      const selState = api.getServerSideSelectionState();

      if (selState.selectAll) {
        // All rows selected (minus toggled-off nodes)
        const context = api.getGridOption("context");
        const totalCount = context?.totalRowCount ?? 0;
        const excludedIds = new Set(selState.toggledNodes || []);
        onSelectAll({
          datasetId,
          totalCount,
          excludedIds,
          filters: filtersRef.current,
          search: searchRef.current,
        });
      } else {
        // Individual selection — collect from loaded nodes
        const ids = [];
        api.forEachNode((node) => {
          if (node.isSelected() && node.data?.row_id) {
            ids.push(node.data.row_id);
          }
        });
        onSetSelection(ids);
      }
    },
    [onSetSelection, onSelectAll, datasetId, search],
  );

  // Refresh grid when filters change
  const refreshGrid = useCallback(() => {
    if (gridApi && datasetId) {
      const ds = createDataSource(
        queryClient,
        datasetId,
        filtersRef,
        searchRef,
      );
      gridApi.setGridOption("serverSideDatasource", ds);
    }
  }, [gridApi, datasetId, queryClient]);

  const setFilters = useCallback(
    (filterFn) => {
      const oldValid = filtersRef.current
        .filter(validateFilter)
        .map(transformFilter);
      const newFilters =
        typeof filterFn === "function" ? filterFn(filters) : filterFn;
      setFiltersState(newFilters);
      filtersRef.current = newFilters;
      const newValid = newFilters.filter(validateFilter).map(transformFilter);
      if (!isEqual(oldValid, newValid)) {
        resetQuerySelection();
        refreshGrid();
      }
    },
    [filters, refreshGrid, resetQuerySelection],
  );

  // Filter panel fields: the dataset's filterable columns.
  const filterFields = useMemo(
    () =>
      columnsToFields(columnDefs, (cd) => {
        const dataType = cd.col?.data_type;
        return {
          id: FILTERABLE_DATA_TYPES.has(dataType) ? cd.field : undefined,
          // Audio columns filter on their duration, a number. Mapped here so
          // other filters that share the adapter keep treating audio as text.
          label:
            dataType === "audio" ? `${cd.headerName} duration` : cd.headerName,
          dataType: dataType === "audio" ? "float" : dataType,
        };
      }),
    [columnDefs],
  );
  const filterValue = useMemo(
    () => toFilterPanelValue(filters, filterFields),
    [filters, filterFields],
  );
  const handleFilterChange = useCallback(
    (rows) => {
      const next = fromFilterPanelValue(rows);
      setFilters(() =>
        next.length ? next : [{ ...DefaultFilter, id: getRandomId() }],
      );
    },
    [setFilters],
  );
  const activeFilterCount = useMemo(
    () => filters.filter(validateFilter).length,
    [filters],
  );

  const handleDatasetChange = (e) => {
    if (e.target.value === datasetId) return;
    resetQuerySelection();
    setDatasetId(e.target.value);
    setSearch("");
    searchRef.current = "";
    filtersRef.current = [];
    setFiltersState([{ ...DefaultFilter, id: getRandomId() }]);
    setFilterOpen(false);
  };

  const isDatasetListLoading =
    isDatasetsLoading || (isDatasetsFetching && !datasets);
  const isDatasetSchemaLoading =
    !!datasetId &&
    (isTableLoading || (isTableFetching && columnDefs.length === 0));

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        overflow: "hidden",
      }}
    >
      {/* Dataset picker + search bar */}
      <Box
        sx={{
          py: 2,
          display: "flex",
          alignItems: "start",
          gap: 2,
          flexWrap: "wrap",
          flexShrink: 0,
        }}
      >
        <TextField
          select
          size="small"
          label="Dataset"
          value={datasetId}
          onChange={handleDatasetChange}
          sx={sourcePickerSx(280)}
          required
          SelectProps={{
            MenuProps: {
              PaperProps: {
                style: { maxHeight: 300, overflowY: "auto" },
              },
            },
          }}
          InputProps={{
            endAdornment: (
              <FieldLoadingAdornment loading={isDatasetListLoading} />
            ),
          }}
          helperText={
            !datasetId ? "Required. Select a dataset to continue." : " "
          }
        >
          <MenuItem value="" disabled>
            {isDatasetListLoading ? "Loading datasets..." : "Choose a dataset"}
          </MenuItem>
          {isDatasetListLoading && (
            <MenuItem disabled>
              <CircularProgress size={14} sx={{ mr: 1 }} />
              Loading datasets...
            </MenuItem>
          )}
          {(datasets || []).map((ds) => (
            <MenuItem key={ds.dataset_id} value={ds.dataset_id}>
              {ds.name}
            </MenuItem>
          ))}
        </TextField>

        {datasetId && (
          <>
            <Box sx={{ flex: "1 1 auto", minWidth: 0 }} />
            <FilterButton
              fields={filterFields}
              value={filterValue}
              onChange={handleFilterChange}
              count={activeFilterCount}
              open={filterOpen}
              onOpenChange={setFilterOpen}
            />
            <TextField
              size="small"
              placeholder="Search in dataset"
              value={search}
              onChange={handleSearchChange}
              onKeyDown={handleSearchKeyDown}
              sx={{ minWidth: 180, flex: "1 1 220px" }}
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">
                    <Iconify
                      icon="solar:magnifier-linear"
                      sx={{ color: "text.disabled" }}
                      width={14}
                    />
                  </InputAdornment>
                ),
              }}
            />
          </>
        )}
      </Box>

      {/* Empty state */}
      {!datasetId && (
        <SelectorEmptyState
          loading={isDatasetListLoading}
          loadingLabel="Loading datasets..."
          title="Select a dataset"
          description="Choose a dataset from the dropdown above to load its datapoints."
          requiredLabel="Dataset"
        />
      )}

      {datasetId && isDatasetSchemaLoading && (
        <SelectorEmptyState
          loading
          title="Loading dataset"
          description="Loading dataset columns and datapoints."
          loadingLabel="Loading dataset..."
        />
      )}

      {/* AG Grid – same as dataset view */}
      {datasetId && columnDefs.length > 0 && (
        <SingleImageViewerProvider>
          <Box
            sx={{
              flex: 1,
              overflow: "hidden",
              display: "flex",
              flexDirection: "column",
            }}
          >
            <Box sx={{ flex: 1, position: "relative" }}>
              <AgGridReact
                ref={gridRef}
                rowHeight={100}
                rowSelection={{ mode: "multiRow" }}
                selectionColumnDef={selectionColumnDef}
                theme={agTheme}
                columnDefs={columnDefs}
                defaultColDef={defaultColDef}
                pagination={false}
                cacheBlockSize={DATASET_ROWS_LIMIT}
                rowBuffer={0}
                maxBlocksInCache={5}
                suppressServerSideFullWidthLoadingRow
                serverSideInitialRowCount={10}
                rowModelType="serverSide"
                onGridReady={onGridReady}
                onSelectionChanged={onSelectionChanged}
                getRowId={({ data }) => data.row_id}
                className="develop-data-grid"
                suppressColumnMoveAnimation
                suppressAnimationFrame
                animateRows={false}
              />
            </Box>
            <StatusBar api={gridApi} />
          </Box>
        </SingleImageViewerProvider>
      )}
    </Box>
  );
}

DatasetRowSelector.propTypes = {
  onSetSelection: PropTypes.func.isRequired,
  onSelectAll: PropTypes.func.isRequired,
  onResetSelection: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Trace Selector – Same AG Grid as tracer view with server-side row model
// ---------------------------------------------------------------------------

const traceDefaultFilterBase = {
  column_id: "",
  filter_config: {
    filter_type: "",
    filter_op: "",
    filter_value: "",
  },
};

export function AnnotationTelemetryFilterPanel({
  selectorType,
  isVoiceProject = false,
  sessionFilterFields,
  ...panelProps
}) {
  const isSession = selectorType === "session";
  const isSpan = selectorType === "span";
  const isVoice = selectorType === "trace" && isVoiceProject;

  return (
    <TraceFilterPanel
      {...panelProps}
      source={isSession ? "sessions" : "traces"}
      tab={
        isSession
          ? undefined
          : isSpan
            ? "spans"
            : isVoice
              ? "voiceCalls"
              : "trace"
      }
      propertyNamespace={
        isSession ? "sessions" : isVoice ? "voice_calls" : "traces"
      }
      // Session rows keep their own list/value transport, but custom keys are
      // stored on the underlying spans just like the Users and Tasks surfaces.
      attributeSource={isSession || isSpan || isVoice ? "spans" : "traces"}
      isSpansView={isSpan}
      isSimulator={isVoice}
      filterFields={isSession ? sessionFilterFields : undefined}
    />
  );
}

AnnotationTelemetryFilterPanel.propTypes = {
  selectorType: PropTypes.oneOf(["trace", "span", "session"]).isRequired,
  isVoiceProject: PropTypes.bool,
  sessionFilterFields: PropTypes.array,
};

function TraceSelector({
  onSetSelection,
  onSelectAll,
  onVoiceProjectChange,
  onProjectChange,
}) {
  const [projectId, setProjectId] = useState("");
  const [versionId, setVersionId] = useState("");
  const [columns, setColumns] = useState([]);
  const [filters, setFilters] = useState([
    { ...traceDefaultFilterBase, id: getRandomId() },
  ]);
  const [dateFilter, setDateFilter] = useState(() => ({
    dateFilter: dateFilterForOption("7D"),
    dateOption: "7D",
  }));
  const [, setFilterDefinition] = useState([]);
  const [filterOpen, setFilterOpen] = useState(false);
  const [filterAnchorEl, setFilterAnchorEl] = useState(null);
  const [openQuickFilter, setOpenQuickFilter] = useState(null);
  const [gridApi, setGridApi] = useState(null);
  const gridRef = useRef(null);
  const filterButtonRef = useRef(null);
  const agTheme = useAgThemeWith(SELECTOR_GRID_THEME_PARAMS);
  const filtersRef = useRef([]);
  // CallLogsGrid client-side paginated selection meta (for the voice
  // branch below). Drives the SelectAllBanner's visibility + count.
  const [simCallMeta, setSimCallMeta] = useState(createEmptyVoiceSelectionMeta);
  const [pageSelectAllMeta, setPageSelectAllMeta] = useState(null);
  const [traceReadFailed, setTraceReadFailed] = useState(false);

  const {
    data: projects,
    isLoading: isProjectsLoading,
    isFetching: isProjectsFetching,
  } = useQuery({
    queryKey: ["projects-list-all-for-traces"],
    queryFn: () => axios.get(endpoints.project.listProjects()),
    select: (d) => d.data?.result?.projects || [],
    staleTime: 1000 * 60 * 5,
  });

  const selectedProject = useMemo(
    () => (projects || []).find((p) => p.id === projectId),
    [projects, projectId],
  );
  const isPrototype = selectedProject?.trace_type === "experiment";

  // Simulator / voice projects render CallLogsGrid (voice-specific
  // columns: Duration / Avg Latency / Turn Count / Talk Ratio / Cost).
  // Matches the main LLM Tracing page for simulator projects.
  const {
    data: projectDetails,
    isLoading: isProjectDetailsLoading,
    isFetching: isProjectDetailsFetching,
  } = useGetProjectDetails(projectId, !!projectId);
  const isVoiceProject = projectDetails?.source === PROJECT_SOURCE.SIMULATOR;

  // Surface voice/simulator state for the backend filter namespace.
  useEffect(() => {
    onVoiceProjectChange?.(isVoiceProject);
  }, [isVoiceProject, onVoiceProjectChange]);

  // Surface the selected project to scope the add-items source resolution.
  useEffect(() => {
    onProjectChange?.(projectId || null);
  }, [projectId, onProjectChange]);

  // Fetch versions for prototype projects
  const {
    data: versions,
    isLoading: isVersionsLoading,
    isFetching: isVersionsFetching,
  } = useQuery({
    queryKey: ["project-versions-dropdown-traces", projectId],
    queryFn: () =>
      axios.get(endpoints.project.runListSearch(), {
        params: { project_id: projectId, page_number: 0, page_size: 200 },
      }),
    select: (d) => d.data?.result?.project_version_ids || [],
    enabled: !!projectId && isPrototype,
    staleTime: 1000 * 60 * 2,
  });

  // TraceFilterPanel output is already the canonical API filter shape. Keep
  // selection fetches and bulk-select payloads on that same shape.
  const validatedMainFilters = useMemo(() => {
    // Don't run it through the legacy Zod validator in ComplexFilter/common.js:
    // its AllowedOperators enum omits `in` / `not_in` (which we promote
    // to for multi-value equals) so the whole filter gets dropped on
    // second apply. We only need to drop the empty-default row.
    return filters.filter((f) => f?.column_id);
  }, [filters]);

  const hasAnnotatorChip = useMemo(
    () => hasAppliedAnnotatorFilter(validatedMainFilters),
    [validatedMainFilters],
  );
  const { data: annotatorFilterOptions = [] } = useDashboardFilterValues({
    metricName: "annotator",
    metricType: "annotation_metric",
    projectIds: projectId ? [projectId] : [],
    source: "traces",
    pageSize: 10,
    enabled: hasAnnotatorChip && !!projectId,
  });
  const filterChipLabelMap = useMemo(
    () => buildAnnotatorFilterChipLabelMap(annotatorFilterOptions),
    [annotatorFilterOptions],
  );

  // Append the date range as a created_at between filter — mirrors
  // `useLLMTracingFilters`. The backend list_traces endpoint + bulk-select
  // resolver both parse it as a standard filter entry.
  const validatedFilters = useMemo(() => {
    const range = dateFilter?.dateFilter;
    if (!range || !range[0] || !range[1]) return validatedMainFilters;
    return [
      ...validatedMainFilters,
      {
        column_id: "created_at",
        filter_config: {
          filter_type: "datetime",
          filter_op: "between",
          filter_value: [
            new Date(range[0]).toISOString(),
            new Date(range[1]).toISOString(),
          ],
        },
      },
    ];
  }, [validatedMainFilters, dateFilter]);

  // Keep filtersRef in sync
  useEffect(() => {
    filtersRef.current = validatedFilters;
  }, [validatedFilters]);

  const traceQuerySignature = JSON.stringify({
    projectId,
    versionId,
    filters: validatedFilters,
  });
  const getTraceBaseParams = useCallback(
    () => ({
      project_id: projectId,
      ...(versionId ? { project_version_id: versionId } : {}),
      filters: JSON.stringify(stripUiFilterKeys(filtersRef.current || [])),
    }),
    [projectId, versionId],
  );
  const requestTracePage = useCallback(
    (requestParams, signal) =>
      readQuery(endpoints.project.getTracesForObserveProject(), {
        params: requestParams,
        signal,
      }),
    [],
  );
  const onTracePageLoaded = useCallback((exactPage, params) => {
    setTraceReadFailed(false);
    const newColumns = normalizeConfigKeys(
      parseTraceSelectorPage(exactPage.response).config,
    );
    if (newColumns) {
      setColumns((previous) =>
        isEqual(previous, newColumns) ? previous : newColumns,
      );
    }
    updateSelectorPageMetadata(exactPage, params);
  }, []);
  const onTracePageFailure = useCallback(() => {
    setTraceReadFailed(true);
  }, []);
  const {
    dataSource,
    continuationPending: traceContinuationPending,
    continueSearch: continueTraceSearch,
  } = useExactSelectorDataSource({
    querySignature: traceQuerySignature,
    targetRowCount: TRACE_ROWS_LIMIT,
    getBaseParams: getTraceBaseParams,
    request: requestTracePage,
    rowsFromResponse: traceSelectorRowsFromResponse,
    metadataFromResponse: traceSelectorMetadataFromResponse,
    rowIdentity: traceSelectorRowIdentity,
    onPageLoaded: onTracePageLoaded,
    onFailure: onTracePageFailure,
  });

  useEffect(() => {
    setTraceReadFailed(false);
  }, [traceQuerySignature]);

  // Build column defs from server config (same as TraceGrid)
  const columnDefs = useMemo(() => {
    if (!columns || columns.length === 0) {
      return TRACE_DEFAULT_COLUMNS;
    }
    return columns
      .filter((col) => !col.groupBy || col.groupBy === "")
      .map((col) => ({ ...getTraceListColumnDefs(col), hide: false }));
  }, [columns]);

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      filter: false,
      resizable: false,
      suppressHeaderMenuButton: true,
      suppressHeaderContextMenu: true,
      flex: 1,
      minWidth: 200,
      cellStyle: {
        padding: 0,
        height: "100%",
        display: "flex",
        flex: 1,
        flexDirection: "column",
      },
      suppressSizeToFit: false,
      sortable: false,
      cellRendererParams: {
        applyQuickFilters: applyQuickFilters(
          setFilters,
          setOpenQuickFilter,
          setFilterOpen,
        ),
      },
    }),
    [],
  );

  // Update filter definition when columns change
  useEffect(() => {
    if (columns.length > 0) {
      const def = generateObserveTraceFilterDefinition(columns, [], null);
      setFilterDefinition(def);
    }
  }, [columns]);

  const onGridReady = useCallback(
    (params) => {
      setGridApi(params.api);
      if (projectId) {
        params.api.setGridOption("serverSideDatasource", dataSource);
      }
    },
    [projectId, dataSource],
  );

  // Refresh datasource when project or filters change
  useEffect(() => {
    if (gridApi && projectId) {
      gridApi.setGridOption("serverSideDatasource", dataSource);
    }
  }, [dataSource, gridApi, projectId]);

  // Opt-in for cross-page select-all (mirrors the trace /
  // sessions tab in LLMTracingView — Phase 3 + 7 of the bulk-select
  // revamp). When ag-grid flips into inverted-selection mode we keep
  // the parent in *manual* selection for just the visible page; the
  // SelectAllBanner then offers the user an explicit "Select all N
  // matching your filter" opt-in before we flip to filter-mode.
  const resetTraceScopedSelection = useCallback(() => {
    setPageSelectAllMeta(null);
    setSimCallMeta(createEmptyVoiceSelectionMeta());
    onSetSelection([]);
  }, [onSetSelection]);
  const previousTraceQuerySignatureRef = useRef(traceQuerySignature);
  useEffect(() => {
    if (previousTraceQuerySignatureRef.current === traceQuerySignature) return;
    previousTraceQuerySignatureRef.current = traceQuerySignature;
    resetTraceScopedSelection();
  }, [resetTraceScopedSelection, traceQuerySignature]);

  const retryTraceRead = useCallback(() => {
    setTraceReadFailed(false);
    retryExactSelectorRead(gridApi);
  }, [gridApi]);

  const voiceSelectAllState = useMemo(
    () => getVoiceSelectorTotalState(simCallMeta),
    [simCallMeta],
  );

  const onSelectionChanged = useCallback(
    (event) => {
      const selectionState = event.api.getServerSideSelectionState();

      if (selectionState.selectAll) {
        // ag-grid inverted selection — all rows considered selected,
        // toggledNodes are the user's exclusions. In the server-side
        // row model only loaded blocks have `.data`; `getRenderedNodes`
        // returns exactly the page currently on screen (matches what
        // `forEachNodeAfterFilterAndSort` would yield for a client-
        // side grid).
        const excludedIds = new Set(selectionState.toggledNodes || []);
        const context = event.api.getGridOption("context") || {};
        const visibleRowIds = [];
        const rendered = event.api.getRenderedNodes?.() || [];
        rendered.forEach((node) => {
          const rowId = node?.data?.trace_id ?? node?.data?.traceId ?? node?.id;
          if (rowId && !excludedIds.has(rowId)) visibleRowIds.push(rowId);
        });
        const totalState = getSelectorSelectAllTotalState(
          context,
          visibleRowIds.length,
        );
        onSetSelection(visibleRowIds);
        setPageSelectAllMeta({
          ...totalState,
          excludedIds,
          visibleCount: visibleRowIds.length,
        });
      } else {
        // Regular manual selection – toggledNodes = selected IDs.
        const ids = selectionState.toggledNodes || [];
        onSetSelection(ids);
        setPageSelectAllMeta(null);
      }
    },
    [onSetSelection],
  );

  const commitFilterModeSelectAll = useCallback(() => {
    if (!pageSelectAllMeta) return;
    onSelectAll({
      totalCount: pageSelectAllMeta.totalCount,
      totalCountIsLowerBound: pageSelectAllMeta.totalCountIsLowerBound,
      hasMore: pageSelectAllMeta.hasMore,
      excludedIds: pageSelectAllMeta.excludedIds,
      projectId,
      projectVersionId: versionId || undefined,
      filters: filtersRef.current,
    });
    setPageSelectAllMeta(null);
  }, [pageSelectAllMeta, onSelectAll, projectId, versionId]);

  const isFilterApplied = useMemo(
    () => filters.some((f) => f.column_id),
    [filters],
  );

  const handleProjectChange = (e) => {
    resetTraceScopedSelection();
    setProjectId(e.target.value);
    setVersionId("");
    setColumns([]);
    setFilters([{ ...traceDefaultFilterBase, id: getRandomId() }]);
    setFilterAnchorEl(null);
    setFilterOpen(false);
  };

  const handleVersionChange = (e) => {
    resetTraceScopedSelection();
    setVersionId(e.target.value);
    setColumns([]);
    setFilters([{ ...traceDefaultFilterBase, id: getRandomId() }]);
    setFilterAnchorEl(null);
    setFilterOpen(false);
  };

  // For prototype projects, require a version to be selected before showing grid
  const canShowGrid = projectId && (!isPrototype || versionId);
  const isProjectListLoading =
    isProjectsLoading || (isProjectsFetching && !projects);
  const isVersionListLoading =
    isVersionsLoading || (isVersionsFetching && !versions);
  const isResolvingProjectKind =
    !!projectId &&
    (isProjectDetailsLoading || (isProjectDetailsFetching && !projectDetails));

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        overflow: "hidden",
      }}
    >
      {/* Project picker + version picker + filter button */}
      <Box
        sx={{
          py: 2,
          display: "flex",
          alignItems: "start",
          gap: 2,
          flexShrink: 0,
          flexWrap: "wrap",
        }}
      >
        <Autocomplete
          size="small"
          loading={isProjectListLoading}
          loadingText="Loading projects..."
          options={projects || []}
          getOptionLabel={(p) => p?.name || ""}
          value={(projects || []).find((p) => p.id === projectId) || null}
          onChange={(_, newValue) =>
            handleProjectChange({
              target: { value: newValue?.id || "" },
            })
          }
          isOptionEqualToValue={(opt, val) => opt?.id === val?.id}
          renderOption={renderProjectAutocompleteOption}
          renderInput={(params) => (
            <TextField
              {...params}
              label="Project"
              placeholder="Choose a project"
              required
              helperText={
                !projectId ? "Required. Select a project to continue." : " "
              }
              InputProps={{
                ...params.InputProps,
                endAdornment: (
                  <>
                    {isProjectListLoading && (
                      <CircularProgress size={16} sx={{ mr: 1 }} />
                    )}
                    {params.InputProps.endAdornment}
                  </>
                ),
              }}
            />
          )}
          ListboxProps={{ style: { maxHeight: 300 } }}
          sx={sourcePickerSx(280)}
        />

        {isPrototype && (
          <TextField
            select
            size="small"
            label="Version"
            value={versionId}
            onChange={handleVersionChange}
            sx={sourcePickerSx(220)}
            required
            InputProps={{
              endAdornment: (
                <FieldLoadingAdornment loading={isVersionListLoading} />
              ),
            }}
            helperText={!versionId ? "Required for experiment projects." : " "}
            SelectProps={{
              MenuProps: {
                PaperProps: { style: { maxHeight: 300, overflowY: "auto" } },
              },
            }}
          >
            <MenuItem value="" disabled>
              {isVersionListLoading
                ? "Loading versions..."
                : "Choose a version"}
            </MenuItem>
            {isVersionListLoading && (
              <MenuItem disabled>
                <CircularProgress size={14} sx={{ mr: 1 }} />
                Loading versions...
              </MenuItem>
            )}
            {(versions || []).map((v) => (
              <MenuItem key={v.id} value={v.id}>
                {v.name}
              </MenuItem>
            ))}
          </TextField>
        )}

        {canShowGrid && (
          <>
            <Box sx={{ flex: 1 }} />
            <DateRangePill
              dateFilter={dateFilter}
              setDateFilter={setDateFilter}
            />
            <IconButton
              ref={filterButtonRef}
              size="small"
              onClick={() => {
                setFilterAnchorEl(filterButtonRef.current);
                setFilterOpen((v) => !v);
              }}
              sx={{
                border: "1px solid",
                borderColor: isFilterApplied ? "primary.main" : "divider",
                p: 0.75,
                bgcolor: (theme) =>
                  isFilterApplied
                    ? alpha(theme.palette.primary.main, 0.12)
                    : "transparent",
              }}
            >
              <SvgColor
                src="/assets/icons/action_buttons/ic_filter.svg"
                sx={{
                  width: 14,
                  height: 14,
                  color: isFilterApplied ? "primary.main" : "text.primary",
                }}
              />
            </IconButton>
          </>
        )}
      </Box>

      {/* New trace filter popover — same component as the main LLM Tracing
          page (ObserveToolbar mounts it via `setIsPrimaryFilterOpen`). */}
      {canShowGrid && (
        <AnnotationTelemetryFilterPanel
          selectorType="trace"
          isVoiceProject={isVoiceProject}
          anchorEl={filterAnchorEl || filterButtonRef.current}
          open={filterOpen}
          onClose={() => setFilterOpen(false)}
          projectId={projectId}
          currentFilters={validatedMainFilters
            .filter((f) => f?.column_id)
            .map(apiFilterToPanel)}
          onApply={(newPanelFilters) => {
            const apiNext = (newPanelFilters || [])
              .map(panelFilterToApi)
              .filter(apiFilterHasValue);
            setFilters(
              apiNext.length
                ? apiNext.map((f) => ({ ...f, id: getRandomId() }))
                : [{ ...traceDefaultFilterBase, id: getRandomId() }],
            );
          }}
        />
      )}

      {/* Active filter chips (excludes the system-managed created_at entry
          — that's surfaced by the Date pill, not the chip bar) */}
      {canShowGrid && (
        <FilterChips
          extraFilters={(validatedMainFilters || []).filter(
            (f) => f?.column_id && f.column_id !== "created_at",
          )}
          fieldLabelMap={filterChipLabelMap}
          onAddFilter={(anchorEl) => {
            setFilterAnchorEl(anchorEl || filterButtonRef.current);
            setFilterOpen(true);
          }}
          onChipClick={(_idx, anchorEl) => {
            setFilterAnchorEl(anchorEl || filterButtonRef.current);
            setFilterOpen(true);
          }}
          onRemoveFilter={(idx) => {
            setFilterAnchorEl(null);
            // FilterChips indexes into the validated list which already
            // stripped empty rows. Map back by column_id + filter_op.
            const snakeChips = (validatedMainFilters || []).filter(
              (f) => f?.column_id && f.column_id !== "created_at",
            );
            const target = snakeChips[idx];
            if (!target) return;
            setFilters((prev) =>
              prev.filter((f) => {
                const colMatches = f?.column_id === target.column_id;
                const opMatches =
                  f?.filter_config?.filter_op ===
                  target?.filter_config?.filter_op;
                return !(colMatches && opMatches);
              }),
            );
          }}
          onClearAll={() => {
            setFilterAnchorEl(null);
            setFilters([{ ...traceDefaultFilterBase, id: getRandomId() }]);
            setFilterOpen(false);
          }}
        />
      )}

      {/* Empty state */}
      {!canShowGrid && (
        <SelectorEmptyState
          loading={!projectId ? isProjectListLoading : isVersionListLoading}
          loadingLabel={
            !projectId ? "Loading projects..." : "Loading versions..."
          }
          title={!projectId ? "Select a project" : "Select a version"}
          description={
            !projectId
              ? "Choose a project from the dropdown above to load its traces."
              : "Choose a version from the dropdown above to load traces."
          }
          requiredLabel={!projectId ? "Project" : "Version"}
        />
      )}

      {canShowGrid && isResolvingProjectKind && (
        <SelectorEmptyState
          loading
          title="Loading project"
          description="Checking project type before loading rows."
          loadingLabel="Loading project..."
        />
      )}

      {/* Voice / simulator projects: use the same CallLogsGrid the main
          LLM Tracing page renders for simulator projects (voice-specific
          columns: Duration, Avg Latency, Turn Count, Talk Ratio, Cost).

          Phase 9 pattern — CallLogsGrid is client-side paginated, so
          clicking the header checkbox only picks the visible page
          (~25 rows). The SelectAllBanner below surfaces the
          cross-page total so the user can opt into filter-mode bulk
          add (same as LLMTracingView's simulator branch). */}
      {canShowGrid && !isResolvingProjectKind && isVoiceProject && (
        <Box
          sx={{
            flex: 1,
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
          }}
        >
          <SelectAllBanner
            visible={
              simCallMeta.isAllOnPageSelected && voiceSelectAllState.hasMore
            }
            // The calls that are added: one without a trace id is not.
            visibleCount={
              simCallMeta.selectedCount ?? simCallMeta.currentPageSize
            }
            pageRowCount={simCallMeta.currentPageSize}
            totalMatching={voiceSelectAllState.totalCount}
            totalMatchingIsLowerBound={
              voiceSelectAllState.totalCountIsLowerBound
            }
            noun="call"
            onSelectAll={() => {
              onSelectAll({
                totalCount: voiceSelectAllState.totalCount,
                totalCountIsLowerBound:
                  voiceSelectAllState.totalCountIsLowerBound,
                hasMore: voiceSelectAllState.hasMore,
                excludedIds: new Set(),
                projectId,
                projectVersionId: versionId || undefined,
                filters: stripUiFilterKeys(validatedFilters || []),
              });
              // Every call is selected now, not those "on this page": the
              // banner goes, as it does over the other tables.
              setSimCallMeta((meta) => ({
                ...meta,
                isAllOnPageSelected: false,
              }));
            }}
          />
          <CallLogsGrid
            module="project"
            id={projectId}
            enabled={!!projectId}
            cellHeight="Short"
            params={{
              project_id: projectId,
              filters: JSON.stringify(
                stripUiFilterKeys(validatedFilters || []),
              ),
            }}
            onSelectionChanged={(traceIds) => {
              onSetSelection(traceIds);
            }}
            onSelectionMeta={setSimCallMeta}
          />
        </Box>
      )}

      {/* Standard trace AG Grid — non-voice projects */}
      {canShowGrid && !isResolvingProjectKind && !isVoiceProject && (
        <Box
          sx={{
            flex: 1,
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
          }}
        >
          <SelectAllBanner
            visible={shouldShowSelectorSelectAll(pageSelectAllMeta)}
            visibleCount={pageSelectAllMeta?.visibleCount || 0}
            totalMatching={
              pageSelectAllMeta
                ? Math.max(
                    pageSelectAllMeta.totalCount -
                      pageSelectAllMeta.excludedIds.size,
                    0,
                  )
                : 0
            }
            totalMatchingIsLowerBound={
              pageSelectAllMeta?.totalCountIsLowerBound === true
            }
            noun="trace"
            onSelectAll={commitFilterModeSelectAll}
          />
          <ExactSelectorReadFailureNotice
            failed={traceReadFailed}
            onRetry={retryTraceRead}
          />
          <ExactSelectorContinuationNotice
            pending={traceContinuationPending}
            onContinue={continueTraceSearch}
          />
          <Box sx={{ flex: 1, position: "relative" }}>
            <AgGridReact
              ref={gridRef}
              className="clean-data-table"
              theme={agTheme}
              rowHeight={ROW_HEIGHT.default}
              columnDefs={columnDefs}
              defaultColDef={defaultColDef}
              rowSelection={{ mode: "multiRow" }}
              pagination={false}
              cacheBlockSize={TRACE_ROWS_LIMIT}
              maxBlocksInCache={3}
              rowBuffer={3}
              suppressServerSideFullWidthLoadingRow
              serverSideInitialRowCount={10}
              rowModelType="serverSide"
              onGridReady={onGridReady}
              onSelectionChanged={onSelectionChanged}
              context={{ disableCellNavigation: true }}
              getRowId={(d) => d?.data?.trace_id ?? d?.data?.traceId}
              animateRows={false}
              blockLoadDebounceMillis={300}
            />
          </Box>
          <StatusBar api={gridApi} />
        </Box>
      )}

      <NumberQuickFilterPopover
        open={Boolean(openQuickFilter)}
        filterData={openQuickFilter}
        onClose={() => setOpenQuickFilter(null)}
        setFilters={setFilters}
      />
    </Box>
  );
}

TraceSelector.propTypes = {
  onSetSelection: PropTypes.func.isRequired,
  onSelectAll: PropTypes.func.isRequired,
  onVoiceProjectChange: PropTypes.func,
  onProjectChange: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Span Selector – Same AG Grid as span view with server-side row model
// ---------------------------------------------------------------------------
function SpanSelector({ onSetSelection, onSelectAll, onProjectChange }) {
  const [projectId, setProjectId] = useState("");
  const [versionId, setVersionId] = useState("");
  const [columns, setColumns] = useState([]);
  const [filters, setFilters] = useState([
    { ...traceDefaultFilterBase, id: getRandomId() },
  ]);
  const [dateFilter, setDateFilter] = useState(() => ({
    dateFilter: dateFilterForOption("7D"),
    dateOption: "7D",
  }));
  const [, setFilterDefinition] = useState([]);
  const [filterOpen, setFilterOpen] = useState(false);
  const [filterAnchorEl, setFilterAnchorEl] = useState(null);
  const [openQuickFilter, setOpenQuickFilter] = useState(null);
  const [gridApi, setGridApi] = useState(null);
  const gridRef = useRef(null);
  const filterButtonRef = useRef(null);
  const agTheme = useAgThemeWith(SELECTOR_GRID_THEME_PARAMS);
  const filtersRef = useRef([]);
  const [pageSelectAllMeta, setPageSelectAllMeta] = useState(null);
  const [spanReadFailed, setSpanReadFailed] = useState(false);

  useEffect(() => {
    onProjectChange?.(projectId || null);
  }, [projectId, onProjectChange]);

  const {
    data: projects,
    isLoading: isProjectsLoading,
    isFetching: isProjectsFetching,
  } = useQuery({
    queryKey: ["projects-list-all-for-spans"],
    queryFn: () => axios.get(endpoints.project.listProjects()),
    select: (d) => d.data?.result?.projects || [],
    staleTime: 1000 * 60 * 5,
  });

  const selectedProject = useMemo(
    () => (projects || []).find((p) => p.id === projectId),
    [projects, projectId],
  );
  const isPrototype = selectedProject?.trace_type === "experiment";

  // Fetch versions for prototype projects
  const {
    data: versions,
    isLoading: isVersionsLoading,
    isFetching: isVersionsFetching,
  } = useQuery({
    queryKey: ["project-versions-dropdown-spans", projectId],
    queryFn: () =>
      axios.get(endpoints.project.runListSearch(), {
        params: { project_id: projectId, page_number: 0, page_size: 200 },
      }),
    select: (d) => d.data?.result?.project_version_ids || [],
    enabled: !!projectId && isPrototype,
    staleTime: 1000 * 60 * 2,
  });

  // TraceFilterPanel's output is already well-formed; skip the Zod
  // round-trip (same rationale as TraceSelector above — the legacy
  // AllowedOperators enum strips `in` / `not_in` and any col_type from
  // panels wired after the schema was last updated, causing repeated
  // applies to silently drop filters).
  const validatedMainFilters = useMemo(() => {
    return filters.filter((f) => f?.column_id);
  }, [filters]);

  const hasAnnotatorChip = useMemo(
    () => hasAppliedAnnotatorFilter(validatedMainFilters),
    [validatedMainFilters],
  );
  const { data: annotatorFilterOptions = [] } = useDashboardFilterValues({
    metricName: "annotator",
    metricType: "annotation_metric",
    projectIds: projectId ? [projectId] : [],
    source: "traces",
    pageSize: 10,
    enabled: hasAnnotatorChip && !!projectId,
  });
  const filterChipLabelMap = useMemo(
    () => buildAnnotatorFilterChipLabelMap(annotatorFilterOptions),
    [annotatorFilterOptions],
  );

  const validatedFilters = useMemo(() => {
    const range = dateFilter?.dateFilter;
    if (!range || !range[0] || !range[1]) return validatedMainFilters;
    return [
      ...validatedMainFilters,
      {
        column_id: "created_at",
        filter_config: {
          filter_type: "datetime",
          filter_op: "between",
          filter_value: [
            new Date(range[0]).toISOString(),
            new Date(range[1]).toISOString(),
          ],
        },
      },
    ];
  }, [validatedMainFilters, dateFilter]);

  // Keep filtersRef in sync
  useEffect(() => {
    filtersRef.current = validatedFilters;
  }, [validatedFilters]);

  const spanQuerySignature = JSON.stringify({
    projectId,
    versionId,
    filters: validatedFilters,
  });
  const getSpanBaseParams = useCallback(
    () => ({
      project_id: projectId,
      ...(versionId ? { project_version_id: versionId } : {}),
      filters: JSON.stringify(stripUiFilterKeys(filtersRef.current || [])),
      // Columns come from the response config; rows need no attributes.
      attribute_keys: "[]",
    }),
    [projectId, versionId],
  );
  const requestSpanPage = useCallback(
    (requestParams, signal) =>
      requestListWithLegacyAttributeKeysFallback({
        request: (params) =>
          readQuery(endpoints.project.getSpansForObserveProject(), {
            params,
            signal,
          }),
        params: requestParams,
      }),
    [],
  );
  const onSpanPageLoaded = useCallback((exactPage, params) => {
    setSpanReadFailed(false);
    const newColumns = normalizeConfigKeys(
      parseSpanSelectorPage(exactPage.response).config,
    );
    if (newColumns) {
      setColumns((previous) =>
        isEqual(previous, newColumns) ? previous : newColumns,
      );
    }
    updateSelectorPageMetadata(exactPage, params);
  }, []);
  const onSpanPageFailure = useCallback(() => {
    setSpanReadFailed(true);
  }, []);
  const {
    dataSource,
    continuationPending: spanContinuationPending,
    continueSearch: continueSpanSearch,
  } = useExactSelectorDataSource({
    querySignature: spanQuerySignature,
    targetRowCount: SPAN_ROWS_LIMIT,
    getBaseParams: getSpanBaseParams,
    request: requestSpanPage,
    rowsFromResponse: spanSelectorRowsFromResponse,
    metadataFromResponse: spanSelectorMetadataFromResponse,
    rowIdentity: spanSelectorRowIdentity,
    onPageLoaded: onSpanPageLoaded,
    onFailure: onSpanPageFailure,
  });

  useEffect(() => {
    setSpanReadFailed(false);
  }, [spanQuerySignature]);

  // Build column defs from server config (reuse getTraceListColumnDefs — same renderers)
  const columnDefs = useMemo(() => {
    if (!columns || columns.length === 0) {
      return SPAN_DEFAULT_COLUMNS;
    }
    return columns
      .filter((col) => !col.groupBy || col.groupBy === "")
      .map((col) => ({ ...getTraceListColumnDefs(col), hide: false }));
  }, [columns]);

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      filter: false,
      resizable: false,
      suppressHeaderMenuButton: true,
      suppressHeaderContextMenu: true,
      flex: 1,
      minWidth: 200,
      cellStyle: {
        padding: 0,
        height: "100%",
        display: "flex",
        flex: 1,
        flexDirection: "column",
      },
      suppressSizeToFit: false,
      sortable: false,
      cellRendererParams: {
        applyQuickFilters: applyQuickFilters(
          setFilters,
          setOpenQuickFilter,
          setFilterOpen,
        ),
      },
    }),
    [],
  );

  // Update filter definition when columns change
  useEffect(() => {
    if (columns.length > 0) {
      const def = generateSpanObserveFilterDefinition(columns, [], null);
      setFilterDefinition(def);
    }
  }, [columns]);

  const onGridReady = useCallback(
    (params) => {
      setGridApi(params.api);
      if (projectId) {
        params.api.setGridOption("serverSideDatasource", dataSource);
      }
    },
    [projectId, dataSource],
  );

  // Refresh datasource when project or filters change
  useEffect(() => {
    if (gridApi && projectId) {
      gridApi.setGridOption("serverSideDatasource", dataSource);
    }
  }, [dataSource, gridApi, projectId]);

  // Opt-in for cross-page select-all — same pattern as
  // TraceSelector above (mirrors LLMTracingView's span tab, Phase 5).
  const resetSpanScopedSelection = useCallback(() => {
    setPageSelectAllMeta(null);
    onSetSelection([]);
  }, [onSetSelection]);
  const previousSpanQuerySignatureRef = useRef(spanQuerySignature);
  useEffect(() => {
    if (previousSpanQuerySignatureRef.current === spanQuerySignature) return;
    previousSpanQuerySignatureRef.current = spanQuerySignature;
    resetSpanScopedSelection();
  }, [resetSpanScopedSelection, spanQuerySignature]);

  const retrySpanRead = useCallback(() => {
    setSpanReadFailed(false);
    retryExactSelectorRead(gridApi);
  }, [gridApi]);

  const onSelectionChanged = useCallback(
    (event) => {
      const selectionState = event.api.getServerSideSelectionState();

      if (selectionState.selectAll) {
        const excludedIds = new Set(selectionState.toggledNodes || []);
        const context = event.api.getGridOption("context") || {};
        const visibleRowIds = [];
        const rendered = event.api.getRenderedNodes?.() || [];
        rendered.forEach((node) => {
          const rowId = spanSelectorRowIdentity(node?.data);
          if (rowId && !excludedIds.has(rowId)) visibleRowIds.push(rowId);
        });
        const totalState = getSelectorSelectAllTotalState(
          context,
          visibleRowIds.length,
        );
        onSetSelection(visibleRowIds);
        setPageSelectAllMeta({
          ...totalState,
          excludedIds,
          visibleCount: visibleRowIds.length,
        });
      } else {
        const ids = selectionState.toggledNodes || [];
        onSetSelection(ids);
        setPageSelectAllMeta(null);
      }
    },
    [onSetSelection],
  );

  const commitFilterModeSelectAll = useCallback(() => {
    if (!pageSelectAllMeta) return;
    onSelectAll({
      totalCount: pageSelectAllMeta.totalCount,
      totalCountIsLowerBound: pageSelectAllMeta.totalCountIsLowerBound,
      hasMore: pageSelectAllMeta.hasMore,
      excludedIds: pageSelectAllMeta.excludedIds,
      projectId,
      projectVersionId: versionId || undefined,
      filters: filtersRef.current,
    });
    setPageSelectAllMeta(null);
  }, [pageSelectAllMeta, onSelectAll, projectId, versionId]);

  const isFilterApplied = useMemo(
    () => filters.some((f) => f.column_id),
    [filters],
  );

  const handleProjectChange = (e) => {
    resetSpanScopedSelection();
    setProjectId(e.target.value);
    setVersionId("");
    setColumns([]);
    setFilters([{ ...traceDefaultFilterBase, id: getRandomId() }]);
    setFilterAnchorEl(null);
    setFilterOpen(false);
  };

  const handleVersionChange = (e) => {
    resetSpanScopedSelection();
    setVersionId(e.target.value);
    setColumns([]);
    setFilters([{ ...traceDefaultFilterBase, id: getRandomId() }]);
    setFilterAnchorEl(null);
    setFilterOpen(false);
  };

  // For prototype projects, require a version to be selected before showing grid
  const canShowGrid = projectId && (!isPrototype || versionId);
  const isProjectListLoading =
    isProjectsLoading || (isProjectsFetching && !projects);
  const isVersionListLoading =
    isVersionsLoading || (isVersionsFetching && !versions);

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        overflow: "hidden",
      }}
    >
      {/* Project picker + version picker + filter button */}
      <Box
        sx={{
          py: 2,
          display: "flex",
          alignItems: "start",
          gap: 2,
          flexShrink: 0,
          flexWrap: "wrap",
        }}
      >
        <Autocomplete
          size="small"
          loading={isProjectListLoading}
          loadingText="Loading projects..."
          options={projects || []}
          getOptionLabel={(p) => p?.name || ""}
          value={(projects || []).find((p) => p.id === projectId) || null}
          onChange={(_, newValue) =>
            handleProjectChange({
              target: { value: newValue?.id || "" },
            })
          }
          isOptionEqualToValue={(opt, val) => opt?.id === val?.id}
          renderOption={renderProjectAutocompleteOption}
          renderInput={(params) => (
            <TextField
              {...params}
              label="Project"
              placeholder="Choose a project"
              required
              helperText={
                !projectId ? "Required. Select a project to continue." : " "
              }
              InputProps={{
                ...params.InputProps,
                endAdornment: (
                  <>
                    {isProjectListLoading && (
                      <CircularProgress size={16} sx={{ mr: 1 }} />
                    )}
                    {params.InputProps.endAdornment}
                  </>
                ),
              }}
            />
          )}
          ListboxProps={{ style: { maxHeight: 300 } }}
          sx={sourcePickerSx(280)}
        />

        {isPrototype && (
          <TextField
            select
            size="small"
            label="Version"
            value={versionId}
            onChange={handleVersionChange}
            sx={sourcePickerSx(220)}
            required
            InputProps={{
              endAdornment: (
                <FieldLoadingAdornment loading={isVersionListLoading} />
              ),
            }}
            helperText={!versionId ? "Required for experiment projects." : " "}
            SelectProps={{
              MenuProps: {
                PaperProps: { style: { maxHeight: 300, overflowY: "auto" } },
              },
            }}
          >
            <MenuItem value="" disabled>
              {isVersionListLoading
                ? "Loading versions..."
                : "Choose a version"}
            </MenuItem>
            {isVersionListLoading && (
              <MenuItem disabled>
                <CircularProgress size={14} sx={{ mr: 1 }} />
                Loading versions...
              </MenuItem>
            )}
            {(versions || []).map((v) => (
              <MenuItem key={v.id} value={v.id}>
                {v.name}
              </MenuItem>
            ))}
          </TextField>
        )}

        {canShowGrid && (
          <>
            <Box sx={{ flex: 1 }} />
            <DateRangePill
              dateFilter={dateFilter}
              setDateFilter={setDateFilter}
            />
            <IconButton
              ref={filterButtonRef}
              size="small"
              onClick={() => {
                setFilterAnchorEl(filterButtonRef.current);
                setFilterOpen((v) => !v);
              }}
              sx={{
                border: "1px solid",
                borderColor: isFilterApplied ? "primary.main" : "divider",
                p: 0.75,
                bgcolor: (theme) =>
                  isFilterApplied
                    ? alpha(theme.palette.primary.main, 0.12)
                    : "transparent",
              }}
            >
              <SvgColor
                src="/assets/icons/action_buttons/ic_filter.svg"
                sx={{
                  width: 14,
                  height: 14,
                  color: isFilterApplied ? "primary.main" : "text.primary",
                }}
              />
            </IconButton>
          </>
        )}
      </Box>

      {canShowGrid && (
        <AnnotationTelemetryFilterPanel
          selectorType="span"
          anchorEl={filterAnchorEl || filterButtonRef.current}
          open={filterOpen}
          onClose={() => setFilterOpen(false)}
          projectId={projectId}
          currentFilters={validatedMainFilters
            .filter((f) => f?.column_id)
            .map(apiFilterToPanel)}
          onApply={(newPanelFilters) => {
            const apiNext = (newPanelFilters || [])
              .map(panelFilterToApi)
              .filter(apiFilterHasValue);
            setFilters(
              apiNext.length
                ? apiNext.map((f) => ({ ...f, id: getRandomId() }))
                : [{ ...traceDefaultFilterBase, id: getRandomId() }],
            );
          }}
        />
      )}

      {canShowGrid && (
        <FilterChips
          extraFilters={(validatedMainFilters || []).filter(
            (f) => f?.column_id && f.column_id !== "created_at",
          )}
          fieldLabelMap={filterChipLabelMap}
          onAddFilter={(anchorEl) => {
            setFilterAnchorEl(anchorEl || filterButtonRef.current);
            setFilterOpen(true);
          }}
          onChipClick={(_idx, anchorEl) => {
            setFilterAnchorEl(anchorEl || filterButtonRef.current);
            setFilterOpen(true);
          }}
          onRemoveFilter={(idx) => {
            setFilterAnchorEl(null);
            const snakeChips = (validatedMainFilters || []).filter(
              (f) => f?.column_id && f.column_id !== "created_at",
            );
            const target = snakeChips[idx];
            if (!target) return;
            setFilters((prev) =>
              prev.filter((f) => {
                const colMatches = f?.column_id === target.column_id;
                const opMatches =
                  f?.filter_config?.filter_op ===
                  target?.filter_config?.filter_op;
                return !(colMatches && opMatches);
              }),
            );
          }}
          onClearAll={() => {
            setFilterAnchorEl(null);
            setFilters([{ ...traceDefaultFilterBase, id: getRandomId() }]);
            setFilterOpen(false);
          }}
        />
      )}

      {/* Empty state */}
      {!canShowGrid && (
        <SelectorEmptyState
          loading={!projectId ? isProjectListLoading : isVersionListLoading}
          loadingLabel={
            !projectId ? "Loading projects..." : "Loading versions..."
          }
          title={!projectId ? "Select a project" : "Select a version"}
          description={
            !projectId
              ? "Choose a project from the dropdown above to load its spans."
              : "Choose a version from the dropdown above to load spans."
          }
          requiredLabel={!projectId ? "Project" : "Version"}
        />
      )}

      {/* AG Grid – same as span view */}
      {canShowGrid && (
        <Box
          sx={{
            flex: 1,
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
          }}
        >
          <SelectAllBanner
            visible={shouldShowSelectorSelectAll(pageSelectAllMeta)}
            visibleCount={pageSelectAllMeta?.visibleCount || 0}
            totalMatching={
              pageSelectAllMeta
                ? Math.max(
                    pageSelectAllMeta.totalCount -
                      pageSelectAllMeta.excludedIds.size,
                    0,
                  )
                : 0
            }
            totalMatchingIsLowerBound={
              pageSelectAllMeta?.totalCountIsLowerBound === true
            }
            noun="span"
            onSelectAll={commitFilterModeSelectAll}
          />
          <ExactSelectorReadFailureNotice
            failed={spanReadFailed}
            onRetry={retrySpanRead}
          />
          <ExactSelectorContinuationNotice
            pending={spanContinuationPending}
            onContinue={continueSpanSearch}
          />
          <Box sx={{ flex: 1, position: "relative" }}>
            <AgGridReact
              ref={gridRef}
              className="clean-data-table"
              theme={agTheme}
              rowHeight={ROW_HEIGHT.default}
              columnDefs={columnDefs}
              defaultColDef={defaultColDef}
              rowSelection={{ mode: "multiRow" }}
              pagination={false}
              cacheBlockSize={SPAN_ROWS_LIMIT}
              maxBlocksInCache={3}
              rowBuffer={3}
              suppressServerSideFullWidthLoadingRow
              serverSideInitialRowCount={10}
              rowModelType="serverSide"
              onGridReady={onGridReady}
              onSelectionChanged={onSelectionChanged}
              context={{ disableCellNavigation: true }}
              getRowId={(d) => spanSelectorRowIdentity(d?.data)}
              animateRows={false}
              blockLoadDebounceMillis={300}
            />
          </Box>
          <StatusBar api={gridApi} />
        </Box>
      )}

      <NumberQuickFilterPopover
        open={Boolean(openQuickFilter)}
        filterData={openQuickFilter}
        onClose={() => setOpenQuickFilter(null)}
        setFilters={setFilters}
      />
    </Box>
  );
}

SpanSelector.propTypes = {
  onSetSelection: PropTypes.func.isRequired,
  onSelectAll: PropTypes.func.isRequired,
  onProjectChange: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Session Selector – Same AG Grid as sessions view with server-side row model
// ---------------------------------------------------------------------------
const SESSION_ROWS_LIMIT = 30;

function SessionSelector({ onSetSelection, onSelectAll, onProjectChange }) {
  const [projectId, setProjectId] = useState("");
  const [versionId, setVersionId] = useState("");
  const [columns, setColumns] = useState([]);
  const [filters, setFilters] = useState([
    { ...sessionDefaultFilterBase, id: getRandomId() },
  ]);
  const [dateFilter, setDateFilter] = useState(() => ({
    dateFilter: dateFilterForOption("6M"),
    dateOption: "6M",
  }));
  const [filterOpen, setFilterOpen] = useState(false);
  const [filterAnchorEl, setFilterAnchorEl] = useState(null);
  const [gridApi, setGridApi] = useState(null);
  const gridRef = useRef(null);
  const filterButtonRef = useRef(null);
  const agTheme = useAgThemeWith(SELECTOR_GRID_THEME_PARAMS);
  const filtersRef = useRef([]);
  const [sessionReadFailed, setSessionReadFailed] = useState(false);

  useEffect(() => {
    onProjectChange?.(projectId || null);
  }, [projectId, onProjectChange]);

  const {
    data: projects,
    isLoading: isProjectsLoading,
    isFetching: isProjectsFetching,
  } = useQuery({
    queryKey: ["projects-list-all-for-sessions"],
    queryFn: () => axios.get(endpoints.project.listProjects()),
    select: (d) => d.data?.result?.projects || [],
    staleTime: 1000 * 60 * 5,
  });

  const selectedProject = useMemo(
    () => (projects || []).find((p) => p.id === projectId),
    [projects, projectId],
  );
  const isPrototype = selectedProject?.trace_type === "experiment";

  // Fetch versions for prototype projects
  const {
    data: versions,
    isLoading: isVersionsLoading,
    isFetching: isVersionsFetching,
  } = useQuery({
    queryKey: ["project-versions-dropdown-sessions", projectId],
    queryFn: () =>
      axios.get(endpoints.project.runListSearch(), {
        params: { project_id: projectId, page_number: 0, page_size: 200 },
      }),
    select: (d) => d.data?.result?.project_version_ids || [],
    enabled: !!projectId && isPrototype,
    staleTime: 1000 * 60 * 2,
  });

  const sessionFilterFields = useMemo(
    () => buildSessionSelectorFilterFields(columns),
    [columns],
  );

  const validatedMainFilters = useMemo(
    () => filters.filter(apiFilterHasValue),
    [filters],
  );

  const hasAnnotatorChip = useMemo(
    () => hasAppliedAnnotatorFilter(validatedMainFilters),
    [validatedMainFilters],
  );
  const { data: annotatorFilterOptions = [] } = useDashboardFilterValues({
    metricName: "annotator",
    metricType: "annotation_metric",
    projectIds: projectId ? [projectId] : [],
    source: "sessions",
    pageSize: 10,
    enabled: hasAnnotatorChip && !!projectId,
  });
  const filterChipLabelMap = useMemo(
    () => buildAnnotatorFilterChipLabelMap(annotatorFilterOptions),
    [annotatorFilterOptions],
  );

  const validatedFilters = useMemo(() => {
    return buildSessionSelectionFilters(validatedMainFilters, dateFilter);
  }, [validatedMainFilters, dateFilter]);

  // Keep filtersRef in sync
  useEffect(() => {
    filtersRef.current = validatedFilters;
  }, [validatedFilters]);

  const sessionQuerySignature = JSON.stringify({
    projectId,
    versionId,
    filters: validatedFilters,
  });
  const getSessionBaseParams = useCallback(
    (request) => ({
      project_id: projectId,
      ...(versionId ? { project_version_id: versionId } : {}),
      sort_params: JSON.stringify(
        request?.sortModel?.map(({ colId, sort }) => ({
          column_id: colId,
          direction: sort,
        })) || [],
      ),
      filters: JSON.stringify(stripUiFilterKeys(filtersRef.current || [])),
    }),
    [projectId, versionId],
  );
  const requestSessionPage = useCallback(
    (requestParams, signal) =>
      readQuery(endpoints.project.projectSessionList(), {
        params: requestParams,
        signal,
      }),
    [],
  );
  const onSessionPageLoaded = useCallback((exactPage, params) => {
    setSessionReadFailed(false);
    const newColumns = normalizeConfigKeys(
      parseSessionSelectorPage(exactPage.response).config,
    );
    if (newColumns) {
      setColumns((previous) =>
        isEqual(previous, newColumns) ? previous : newColumns,
      );
    }
    updateSelectorPageMetadata(exactPage, params);
  }, []);
  const onSessionPageFailure = useCallback(() => {
    setSessionReadFailed(true);
  }, []);
  const {
    dataSource,
    continuationPending: sessionContinuationPending,
    continueSearch: continueSessionSearch,
  } = useExactSelectorDataSource({
    querySignature: sessionQuerySignature,
    targetRowCount: SESSION_ROWS_LIMIT,
    getBaseParams: getSessionBaseParams,
    request: requestSessionPage,
    rowsFromResponse: sessionSelectorRowsFromResponse,
    metadataFromResponse: sessionSelectorMetadataFromResponse,
    rowIdentity: sessionSelectorRowIdentity,
    onPageLoaded: onSessionPageLoaded,
    onFailure: onSessionPageFailure,
  });

  useEffect(() => {
    setSessionReadFailed(false);
  }, [sessionQuerySignature]);

  // Build column defs from server config (same as Session-grid)
  const columnDefs = useMemo(() => {
    if (!columns || columns.length === 0) {
      return [
        {
          field: "session_id",
          headerName: "Session ID",
          flex: 1,
          minWidth: 200,
        },
        {
          field: "firstMessage",
          headerName: "First Message",
          flex: 1,
          minWidth: 200,
        },
        {
          field: "duration",
          headerName: "Duration",
          flex: 1,
          minWidth: 200,
          cellStyle: { fontVariantNumeric: "tabular-nums" },
        },
        {
          field: "startTime",
          headerName: "Start Time",
          flex: 1,
          minWidth: 200,
        },
        {
          field: "totalCost",
          headerName: "Total Cost",
          cellStyle: { fontVariantNumeric: "tabular-nums" },
          flex: 1,
          minWidth: 200,
        },
      ];
    }
    return columns.map((col) => ({
      ...getSessionListColumnDef(col),
      hide: false,
    }));
  }, [columns]);

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      filter: false,
      resizable: true,
      suppressSizeToFit: false,
      cellStyle: {
        padding: "0px 20px",
        fontSize: "11px",
        height: "100%",
      },
    }),
    [],
  );

  const onGridReady = useCallback(
    (params) => {
      setGridApi(params.api);
      if (projectId) {
        params.api.setGridOption("serverSideDatasource", dataSource);
      }
    },
    [projectId, dataSource],
  );

  // Refresh datasource when project or filters change
  useEffect(() => {
    if (gridApi && projectId) {
      gridApi.setGridOption("serverSideDatasource", dataSource);
    }
  }, [dataSource, gridApi, projectId]);

  const retrySessionRead = useCallback(() => {
    setSessionReadFailed(false);
    retryExactSelectorRead(gridApi);
  }, [gridApi]);

  const [pageSelectAllMeta, setPageSelectAllMeta] = useState(null);

  const resetSessionScopedSelection = useCallback(() => {
    setPageSelectAllMeta(null);
    onSetSelection([]);
  }, [onSetSelection]);
  const previousSessionQuerySignatureRef = useRef(sessionQuerySignature);
  useEffect(() => {
    if (previousSessionQuerySignatureRef.current === sessionQuerySignature) {
      return;
    }
    previousSessionQuerySignatureRef.current = sessionQuerySignature;
    resetSessionScopedSelection();
  }, [resetSessionScopedSelection, sessionQuerySignature]);

  // Handle row selection. Session rows use the backend `session_id` field as
  // the row id; filter-mode select-all sends the same canonical ids to the API.
  const onSelectionChanged = useCallback(
    (event) => {
      const selectionState = event.api.getServerSideSelectionState?.() || {};

      if (selectionState.selectAll) {
        const baseMeta = buildSessionSelectAllMeta(event.api);
        const totalState = getSelectorSelectAllTotalState(
          event.api.getGridOption("context") || {},
          baseMeta?.visibleCount || 0,
        );
        const selectAllMeta = baseMeta ? { ...baseMeta, ...totalState } : null;
        onSetSelection(selectAllMeta?.visibleRowIds || []);
        setPageSelectAllMeta(selectAllMeta);
        return;
      }

      const ids = selectionState.toggledNodes || [];
      onSetSelection(ids);
      setPageSelectAllMeta(null);
    },
    [onSetSelection],
  );

  const commitFilterModeSelectAll = useCallback(() => {
    if (!pageSelectAllMeta) return;
    onSelectAll({
      totalCount: pageSelectAllMeta.totalCount,
      totalCountIsLowerBound: pageSelectAllMeta.totalCountIsLowerBound,
      hasMore: pageSelectAllMeta.hasMore,
      excludedIds: pageSelectAllMeta.excludedIds,
      projectId,
      projectVersionId: versionId || undefined,
      filters: filtersRef.current,
    });
    setPageSelectAllMeta(null);
  }, [pageSelectAllMeta, onSelectAll, projectId, versionId]);

  const isFilterApplied = useMemo(
    () => filters.some((f) => f.column_id),
    [filters],
  );

  const handleProjectChange = (e) => {
    resetSessionScopedSelection();
    setProjectId(e.target.value);
    setVersionId("");
    setColumns([]);
    setFilters([{ ...sessionDefaultFilterBase, id: getRandomId() }]);
    setFilterAnchorEl(null);
    setFilterOpen(false);
  };

  const handleVersionChange = (e) => {
    resetSessionScopedSelection();
    setVersionId(e.target.value);
    setColumns([]);
    setFilters([{ ...sessionDefaultFilterBase, id: getRandomId() }]);
    setFilterAnchorEl(null);
    setFilterOpen(false);
  };

  // For prototype projects, require a version to be selected before showing grid
  const canShowGrid = projectId && (!isPrototype || versionId);
  const isProjectListLoading =
    isProjectsLoading || (isProjectsFetching && !projects);
  const isVersionListLoading =
    isVersionsLoading || (isVersionsFetching && !versions);

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        overflow: "hidden",
      }}
    >
      {/* Project picker + version picker + filter button */}
      <Box
        sx={{
          py: 2,
          display: "flex",
          alignItems: "start",
          gap: 2,
          flexShrink: 0,
          flexWrap: "wrap",
        }}
      >
        <Autocomplete
          size="small"
          loading={isProjectListLoading}
          loadingText="Loading projects..."
          options={projects || []}
          getOptionLabel={(p) => p?.name || ""}
          value={(projects || []).find((p) => p.id === projectId) || null}
          onChange={(_, newValue) =>
            handleProjectChange({
              target: { value: newValue?.id || "" },
            })
          }
          isOptionEqualToValue={(opt, val) => opt?.id === val?.id}
          renderOption={renderProjectAutocompleteOption}
          renderInput={(params) => (
            <TextField
              {...params}
              label="Project"
              placeholder="Choose a project"
              required
              helperText={
                !projectId ? "Required. Select a project to continue." : " "
              }
              InputProps={{
                ...params.InputProps,
                endAdornment: (
                  <>
                    {isProjectListLoading && (
                      <CircularProgress size={16} sx={{ mr: 1 }} />
                    )}
                    {params.InputProps.endAdornment}
                  </>
                ),
              }}
            />
          )}
          ListboxProps={{ style: { maxHeight: 300 } }}
          sx={sourcePickerSx(280)}
        />

        {isPrototype && (
          <TextField
            select
            size="small"
            label="Version"
            value={versionId}
            onChange={handleVersionChange}
            sx={sourcePickerSx(220)}
            required
            InputProps={{
              endAdornment: (
                <FieldLoadingAdornment loading={isVersionListLoading} />
              ),
            }}
            helperText={!versionId ? "Required for experiment projects." : " "}
            SelectProps={{
              MenuProps: {
                PaperProps: { style: { maxHeight: 300, overflowY: "auto" } },
              },
            }}
          >
            <MenuItem value="" disabled>
              {isVersionListLoading
                ? "Loading versions..."
                : "Choose a version"}
            </MenuItem>
            {isVersionListLoading && (
              <MenuItem disabled>
                <CircularProgress size={14} sx={{ mr: 1 }} />
                Loading versions...
              </MenuItem>
            )}
            {(versions || []).map((v) => (
              <MenuItem key={v.id} value={v.id}>
                {v.name}
              </MenuItem>
            ))}
          </TextField>
        )}

        {canShowGrid && (
          <Box
            sx={{
              ml: "auto",
              pt: 0.5,
              display: "flex",
              alignItems: "center",
              gap: 1,
              flexShrink: 0,
            }}
          >
            <DateRangePill
              dateFilter={dateFilter}
              setDateFilter={setDateFilter}
              sx={{ height: 36 }}
            />
            <IconButton
              ref={filterButtonRef}
              size="small"
              onClick={() => {
                setFilterAnchorEl(filterButtonRef.current);
                setFilterOpen((v) => !v);
              }}
              sx={{
                width: 36,
                border: "1px solid",
                borderColor: isFilterApplied ? "primary.main" : "divider",
                p: 0.75,
                bgcolor: (theme) =>
                  isFilterApplied
                    ? alpha(theme.palette.primary.main, 0.12)
                    : "transparent",
              }}
            >
              <SvgColor
                src="/assets/icons/action_buttons/ic_filter.svg"
                sx={{
                  width: 14,
                  height: 14,
                  color: isFilterApplied ? "primary.main" : "text.primary",
                }}
              />
            </IconButton>
          </Box>
        )}
      </Box>

      {canShowGrid && (
        <AnnotationTelemetryFilterPanel
          selectorType="session"
          sessionFilterFields={sessionFilterFields}
          anchorEl={filterAnchorEl || filterButtonRef.current}
          open={filterOpen}
          onClose={() => setFilterOpen(false)}
          projectId={projectId}
          currentFilters={validatedMainFilters
            .filter((f) => f?.column_id)
            .map(apiFilterToPanel)}
          onApply={(newPanelFilters) => {
            const apiNext = (newPanelFilters || [])
              .map(panelFilterToApi)
              .filter(apiFilterHasValue);
            setFilters(
              apiNext.length
                ? apiNext.map((f) => ({ ...f, id: getRandomId() }))
                : [{ ...sessionDefaultFilterBase, id: getRandomId() }],
            );
          }}
        />
      )}

      {canShowGrid && (
        <FilterChips
          extraFilters={(validatedMainFilters || []).filter(
            (f) => f?.column_id && f.column_id !== SESSION_DATE_FILTER_COLUMN,
          )}
          fieldLabelMap={filterChipLabelMap}
          onAddFilter={(anchorEl) => {
            setFilterAnchorEl(anchorEl || filterButtonRef.current);
            setFilterOpen(true);
          }}
          onChipClick={(_idx, anchorEl) => {
            setFilterAnchorEl(anchorEl || filterButtonRef.current);
            setFilterOpen(true);
          }}
          onRemoveFilter={(idx) => {
            setFilterAnchorEl(null);
            const snakeChips = (validatedMainFilters || []).filter(
              (f) => f?.column_id && f.column_id !== SESSION_DATE_FILTER_COLUMN,
            );
            const target = snakeChips[idx];
            if (!target) return;
            setFilters((prev) =>
              prev.filter((f) => {
                const colMatches = f?.column_id === target.column_id;
                const opMatches =
                  f?.filter_config?.filter_op ===
                  target?.filter_config?.filter_op;
                return !(colMatches && opMatches);
              }),
            );
          }}
          onClearAll={() => {
            setFilterAnchorEl(null);
            setFilters([{ ...sessionDefaultFilterBase, id: getRandomId() }]);
            setFilterOpen(false);
          }}
        />
      )}

      {/* Empty state */}
      {!canShowGrid && (
        <SelectorEmptyState
          loading={!projectId ? isProjectListLoading : isVersionListLoading}
          loadingLabel={
            !projectId ? "Loading projects..." : "Loading versions..."
          }
          title={!projectId ? "Select a project" : "Select a version"}
          description={
            !projectId
              ? "Choose a project from the dropdown above to load its sessions."
              : "Choose a version from the dropdown above to load sessions."
          }
          requiredLabel={!projectId ? "Project" : "Version"}
        />
      )}

      {/* AG Grid – same as sessions view */}
      {canShowGrid && (
        <Box
          sx={{
            flex: 1,
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
          }}
        >
          <SelectAllBanner
            visible={shouldShowSelectorSelectAll(pageSelectAllMeta)}
            visibleCount={pageSelectAllMeta?.visibleCount || 0}
            totalMatching={
              pageSelectAllMeta
                ? Math.max(
                    pageSelectAllMeta.totalCount -
                      pageSelectAllMeta.excludedIds.size,
                    0,
                  )
                : 0
            }
            totalMatchingIsLowerBound={
              pageSelectAllMeta?.totalCountIsLowerBound === true
            }
            noun="session"
            onSelectAll={commitFilterModeSelectAll}
          />
          <ExactSelectorReadFailureNotice
            failed={sessionReadFailed}
            onRetry={retrySessionRead}
          />
          <ExactSelectorContinuationNotice
            pending={sessionContinuationPending}
            onContinue={continueSessionSearch}
          />
          <Box sx={{ flex: 1, position: "relative" }}>
            <AgGridReact
              ref={gridRef}
              className="clean-data-table"
              theme={agTheme}
              rowHeight={ROW_HEIGHT.default}
              columnDefs={columnDefs}
              defaultColDef={defaultColDef}
              rowSelection={{ mode: "multiRow" }}
              pagination={false}
              cacheBlockSize={SESSION_ROWS_LIMIT}
              maxBlocksInCache={3}
              suppressServerSideFullWidthLoadingRow
              serverSideInitialRowCount={5}
              rowModelType="serverSide"
              onGridReady={onGridReady}
              onSelectionChanged={onSelectionChanged}
              getRowId={({ data }) => data.session_id}
              suppressRowClickSelection
              animateRows={false}
              blockLoadDebounceMillis={300}
            />
          </Box>
          <StatusBar api={gridApi} />
        </Box>
      )}
    </Box>
  );
}

SessionSelector.propTypes = {
  onSetSelection: PropTypes.func.isRequired,
  onSelectAll: PropTypes.func.isRequired,
  onProjectChange: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Simulation Selector – Test → Execution Run → Call Executions
// ---------------------------------------------------------------------------
const SIMULATION_ROWS_LIMIT = 20;

function getNestedValue(source, key) {
  if (!source || !key) return undefined;
  if (!key.includes(".")) return source[key];
  return key.split(".").reduce((current, part) => current?.[part], source);
}

function getCallValue(data, keys) {
  const latencyMetrics =
    data?.customer_latency_metrics ||
    data?.customerLatencyMetrics ||
    data?.call_details?.customer_latency_metrics ||
    data?.callDetails?.customerLatencyMetrics;
  const sources = [
    data,
    data?.call_details,
    data?.callDetails,
    data?.call_metadata,
    data?.callMetadata,
    data?.conversation_metrics_data,
    data?.conversationMetricsData,
    latencyMetrics,
    latencyMetrics?.systemMetrics,
    latencyMetrics?.system_metrics,
    latencyMetrics?.detailed_data,
    latencyMetrics?.detailedData,
  ].filter(Boolean);

  for (const key of keys) {
    for (const source of sources) {
      const value = getNestedValue(source, key);
      if (value !== undefined && value !== null && value !== "") return value;
    }
  }
  return null;
}

function formatNumber(value, options = {}) {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return value == null ? "-" : String(value);
  return new Intl.NumberFormat("en-US", {
    maximumFractionDigits: options.maximumFractionDigits ?? 2,
    minimumFractionDigits: options.minimumFractionDigits ?? 0,
  }).format(numeric);
}

function formatSeconds(value) {
  if (value === null || value === undefined || value === "") return "-";
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return value == null ? "-" : String(value);
  if (numeric >= 60) {
    const totalSeconds = Math.round(numeric);
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;
    return `${minutes}:${String(seconds).padStart(2, "0")}`;
  }
  return `${formatNumber(numeric, { maximumFractionDigits: 2 })}s`;
}

function formatMilliseconds(value) {
  if (value === null || value === undefined || value === "") return "-";
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return value == null ? "-" : String(value);
  if (numeric >= 1000) {
    return `${formatNumber(numeric / 1000, { maximumFractionDigits: 2 })}s`;
  }
  return `${Math.round(numeric)}ms`;
}

function formatCurrencyCents(value) {
  return formatExactMoney(multiplyMoneyValues(value, "0.01"), {
    missing: "-",
    grouping: true,
    minimumFractionDigits: Number(value) === 0 ? 0 : 2,
  });
}

function formatCurrencyDollars(value) {
  return formatExactMoney(value, {
    missing: "-",
    grouping: true,
    minimumFractionDigits: Number(value) === 0 ? 0 : 2,
  });
}

function formatGenericSimulationValue(value) {
  if (value === null || value === undefined || value === "") return "-";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (Array.isArray(value))
    return value.map(formatGenericSimulationValue).join(", ");
  if (typeof value === "object") {
    if ("value" in value) return formatGenericSimulationValue(value.value);
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

function formatLatency(data) {
  return formatMilliseconds(
    getCallValue(data, [
      "avg_agent_latency",
      "avg_agent_latency_ms",
      "avgAgentLatencyMs",
      "avg_latency_ms",
      "average_latency_ms",
      "latency",
      "latency_ms",
      "turnLatencyAverage",
      "turn_latency_average",
    ]),
  );
}

function formatAgentTalkPercentage(data) {
  const direct = getCallValue(data, [
    "agent_talk_percentage",
    "agentTalkPercentage",
    "bot_pct",
    "botPct",
  ]);
  if (direct !== null) {
    return `${formatNumber(direct, { maximumFractionDigits: 1 })}%`;
  }

  const ratio = getCallValue(data, ["talk_ratio", "talkRatio"]);
  if (ratio === null) return "-";

  if (ratio && typeof ratio === "object") {
    const objectValue = ratio.bot_pct ?? ratio.botPct ?? ratio.agent_pct;
    return objectValue == null
      ? "-"
      : `${formatNumber(objectValue, { maximumFractionDigits: 1 })}%`;
  }

  const numericRatio = Number(ratio);
  if (Number.isFinite(numericRatio) && numericRatio >= 0) {
    const denominator = numericRatio + 1;
    if (denominator > 0) {
      return `${formatNumber((numericRatio / denominator) * 100, {
        maximumFractionDigits: 1,
      })}%`;
    }
  }

  return "-";
}

function formatCost(data) {
  const cents = getCallValue(data, [
    "customer_cost_cents",
    "customerCostCents",
    "cost_cents",
    "costCents",
    "total_cost_cents",
    "totalCostCents",
  ]);
  if (cents !== null) return formatCurrencyCents(cents);

  const dollars = getCallValue(data, [
    "customer_cost_breakdown.total",
    "customerCostBreakdown.total",
    "cost_breakdown.total",
    "costBreakdown.total",
    "total_cost",
    "totalCost",
    "cost",
  ]);
  return dollars !== null ? formatCurrencyDollars(dollars) : "-";
}

function SimulationTextCellRenderer({ value, valueFormatted }) {
  const displayValue = valueFormatted ?? value;
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Typography variant="body2" noWrap title={String(displayValue ?? "")}>
        {formatGenericSimulationValue(displayValue)}
      </Typography>
    </Box>
  );
}

SimulationTextCellRenderer.propTypes = {
  value: PropTypes.any,
  valueFormatted: PropTypes.any,
};

function CallStatusCellRenderer({ data }) {
  if (!data) return null;
  const details = data.call_details || data;
  const status = details?.status || data.status;
  if (!status) return null;
  const colorMap = {
    completed: "success",
    Completed: "success",
    failed: "error",
    Failed: "error",
    in_progress: "info",
    Running: "info",
    pending: "warning",
    Pending: "warning",
  };
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <StatusBadge
        status={status}
        label={String(status)}
        role={CHIP_ROLE[colorMap[status] || "default"]}
      />
    </Box>
  );
}

CallStatusCellRenderer.propTypes = {
  data: PropTypes.object,
};

function CallDetailSimpleCellRenderer({ data }) {
  if (!data) return null;
  const details = data.call_details || data;
  const name =
    details.customer_name ||
    details.scenario ||
    details.call_summary ||
    details.phone_number ||
    "";
  const type =
    details.simulation_call_type || details.call_type || data.call_type || "";
  const startTime =
    details.start_time ||
    details.started_at ||
    data.timestamp ||
    data.started_at;
  const timeStr = startTime
    ? new Date(startTime).toLocaleString("en-US", {
        month: "2-digit",
        day: "2-digit",
        year: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "";
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
        height: "100%",
        gap: 0.25,
      }}
    >
      <Typography variant="body2" noWrap fontWeight={500}>
        {name || type || "Call"}
      </Typography>
      {(timeStr || type) && (
        <Typography variant="caption" color="text.secondary">
          {[type, timeStr].filter(Boolean).join(" - ")}
        </Typography>
      )}
    </Box>
  );
}

CallDetailSimpleCellRenderer.propTypes = {
  data: PropTypes.object,
};

function formatExecutionRunLabel(run) {
  const scenario = run.scenarios || "No scenarios";
  const startedAt = run.start_time;
  const time = startedAt
    ? new Date(startedAt).toLocaleString("en-US", {
        month: "2-digit",
        day: "2-digit",
        year: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "";
  const status = run.status || "";
  return `${scenario}${time ? ` - ${time}` : ""}${status ? ` (${status})` : ""}`;
}

const SIMULATION_STATIC_COLUMNS = [
  {
    id: "call_details",
    headerName: "Call Details",
    flex: 2,
    minWidth: 260,
    cellRenderer: CallDetailSimpleCellRenderer,
  },
  {
    id: "status",
    headerName: "Status",
    flex: 0.8,
    minWidth: 120,
    valueGetter: (params) => getCallValue(params.data, ["status"]),
    cellRenderer: CallStatusCellRenderer,
  },
  {
    id: "timestamp",
    headerName: "Timestamp",
    flex: 1,
    minWidth: 170,
    valueGetter: (params) =>
      getCallValue(params.data, ["timestamp", "started_at", "start_time"]),
    valueFormatter: (params) => {
      if (!params.value) return "-";
      try {
        return new Date(params.value).toLocaleString("en-US", {
          month: "2-digit",
          day: "2-digit",
          year: "numeric",
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
        });
      } catch {
        return "-";
      }
    },
  },
  {
    id: "duration",
    headerName: "Duration",
    flex: 0.7,
    minWidth: 115,
    valueGetter: (params) =>
      formatSeconds(
        getCallValue(params.data, ["duration", "duration_seconds"]),
      ),
  },
  {
    id: "latency",
    headerName: "Latency",
    flex: 0.7,
    minWidth: 115,
    valueGetter: (params) => formatLatency(params.data),
  },
  {
    id: "turn_count",
    headerName: "Turn Count",
    flex: 0.7,
    minWidth: 115,
    valueGetter: (params) =>
      formatGenericSimulationValue(getCallValue(params.data, ["turn_count"])),
  },
  {
    id: "agent_talk_percentage",
    headerName: "Agent Talk (%)",
    flex: 0.8,
    minWidth: 135,
    valueGetter: (params) => formatAgentTalkPercentage(params.data),
  },
  {
    id: "cost_cents",
    headerName: "Cost",
    flex: 0.7,
    minWidth: 105,
    valueGetter: (params) => formatCost(params.data),
  },
  {
    id: "ended_reason",
    headerName: "Ended Reason",
    flex: 1,
    minWidth: 150,
    valueGetter: (params) =>
      formatGenericSimulationValue(getCallValue(params.data, ["ended_reason"])),
  },
  {
    id: "call_type",
    headerName: "Type",
    flex: 0.7,
    minWidth: 105,
    valueGetter: (params) =>
      formatGenericSimulationValue(getCallValue(params.data, ["call_type"])),
  },
  {
    id: "overall_score",
    headerName: "Overall Score",
    flex: 0.8,
    minWidth: 130,
    valueGetter: (params) =>
      formatGenericSimulationValue(
        getCallValue(params.data, ["overall_score"]),
      ),
  },
];

const SIMULATION_COLUMN_ALIASES = {
  avg_agent_latency: "latency",
  avg_agent_latency_ms: "latency",
  avgAgentLatencyMs: "latency",
  avg_latency_ms: "latency",
  avgLatencyMs: "latency",
  average_latency_ms: "latency",
  latency_ms: "latency",
  customer_cost_cents: "cost_cents",
  customerCostCents: "cost_cents",
  cost: "cost_cents",
  costCents: "cost_cents",
  total_cost: "cost_cents",
  total_cost_cents: "cost_cents",
  totalCost: "cost_cents",
  totalCostCents: "cost_cents",
  responseTime: "response_time",
  avg_response_time_ms: "response_time",
  average_response_time_ms: "response_time",
  response_time_ms: "response_time",
  responseTimeMs: "response_time",
  response_time_seconds: "response_time",
  responseTimeSeconds: "response_time",
  agentTalkPercentage: "agent_talk_percentage",
};

function normalizeSimulationColumnId(columnId) {
  return SIMULATION_COLUMN_ALIASES[columnId] || columnId;
}

const SIMULATION_HIDDEN_COLUMN_IDS = new Set([
  // Voice observability keeps Response Time hidden, so do not surface it in the
  // Add Items picker even when older execution column orders include aliases.
  "response_time",
]);

function createDynamicSimulationColumn(col) {
  const columnId = col.id;
  const headerName = col.column_name || columnId;

  if (col.type === "scenario_dataset_column") {
    return {
      headerName,
      field: columnId,
      colId: columnId,
      flex: 1,
      minWidth: 160,
      valueGetter: (params) =>
        formatGenericSimulationValue(params.data?.scenario_columns?.[columnId]),
      cellRenderer: SimulationTextCellRenderer,
    };
  }

  if (col.type === "evaluation") {
    return {
      headerName,
      field: columnId,
      colId: columnId,
      flex: 1,
      minWidth: 160,
      valueGetter: (params) =>
        formatGenericSimulationValue(params.data?.eval_metrics?.[columnId]),
      cellRenderer: SimulationTextCellRenderer,
    };
  }

  if (col.type === "tool_evaluation") {
    return {
      headerName,
      field: columnId,
      colId: columnId,
      flex: 1,
      minWidth: 160,
      valueGetter: (params) =>
        formatGenericSimulationValue(
          params.data?.tool_outputs?.[col.column_name],
        ),
      cellRenderer: SimulationTextCellRenderer,
    };
  }

  return {
    headerName,
    field: columnId,
    colId: columnId,
    flex: 1,
    minWidth: 140,
    valueGetter: (params) =>
      formatGenericSimulationValue(getCallValue(params.data, [columnId])),
    cellRenderer: SimulationTextCellRenderer,
  };
}

// eslint-disable-next-line react-refresh/only-export-components
export function buildSimulationSelectorColumnDefs(columnOrder = []) {
  const staticById = new Map(
    SIMULATION_STATIC_COLUMNS.flatMap((column) => [
      [column.id, column],
      [normalizeSimulationColumnId(column.id), column],
    ]),
  );
  const seen = new Set();
  const columns = [];

  const addColumn = (column) => {
    const columnId = column.colId || column.field || column.id;
    const normalizedColumnId = normalizeSimulationColumnId(columnId);
    if (
      !columnId ||
      SIMULATION_HIDDEN_COLUMN_IDS.has(normalizedColumnId) ||
      seen.has(normalizedColumnId)
    )
      return;
    seen.add(normalizedColumnId);
    columns.push({
      cellRenderer: SimulationTextCellRenderer,
      ...column,
      field: column.field || column.id,
      colId: columnId,
    });
  };

  SIMULATION_STATIC_COLUMNS.forEach(addColumn);

  columnOrder.forEach((col) => {
    if (!col?.id) return;
    const columnId = col.id;
    const normalizedColumnId = normalizeSimulationColumnId(columnId);
    if (
      SIMULATION_HIDDEN_COLUMN_IDS.has(normalizedColumnId) ||
      seen.has(normalizedColumnId)
    )
      return;
    const staticColumn =
      staticById.get(columnId) || staticById.get(normalizedColumnId);
    addColumn(
      staticColumn
        ? {
            ...staticColumn,
            headerName: col.column_name || staticColumn.headerName,
          }
        : createDynamicSimulationColumn({ ...col, id: columnId }),
    );
  });

  return columns;
}

const simulationDefaultFilterBase = {
  column_id: "",
  filter_config: {
    filter_type: "",
    filter_op: "",
    filter_value: "",
  },
};

function SimulationSelector({ onSetSelection }) {
  const [testId, setTestId] = useState("");
  const [executionRunId, setExecutionRunId] = useState("");
  const [gridApi, setGridApi] = useState(null);
  const [simulationColumnOrder, setSimulationColumnOrder] = useState([]);
  const [filters, setFilters] = useState([
    { ...simulationDefaultFilterBase, id: getRandomId() },
  ]);
  const [filterOpen, setFilterOpen] = useState(false);
  const [filterAnchorEl, setFilterAnchorEl] = useState(null);
  const filterButtonRef = useRef(null);
  const columnOrderSignatureRef = useRef("");
  const gridRef = useRef(null);
  const agTheme = useAgThemeWith(SELECTOR_GRID_THEME_PARAMS);
  const queryClient = useQueryClient();

  // 1. Fetch list of tests (infinite)
  const {
    testsList: tests,
    fetchNextPage: fetchNextTestsPage,
    isFetchingNextPage: isFetchingNextTestsPage,
    isFetching: isFetchingTests,
  } = useTestRunsList();

  const handleTestsMenuScroll = useCallback(
    (e) => {
      const el = e.target;
      if (
        el.scrollHeight - el.scrollTop - el.clientHeight < 50 &&
        !isFetchingNextTestsPage
      ) {
        fetchNextTestsPage();
      }
    },
    [isFetchingNextTestsPage, fetchNextTestsPage],
  );

  // 2. Fetch execution runs for selected test
  const {
    data: executionRuns,
    isLoading: isExecutionRunsLoading,
    isFetching: isExecutionRunsFetching,
  } = useQuery({
    queryKey: ["sim-execution-runs-dropdown", testId],
    queryFn: () =>
      axios.get(endpoints.runTests.detailExecutions(testId), {
        params: { page: 1, limit: 100 },
      }),
    select: (d) => d.data?.results || [],
    enabled: !!testId,
    staleTime: 1000 * 60 * 2,
  });

  const validatedFilters = useMemo(
    () => filters.filter(apiFilterHasValue),
    [filters],
  );

  const serializedFilters = useMemo(
    () => JSON.stringify(stripUiFilterKeys(validatedFilters)),
    [validatedFilters],
  );

  // 3. Server-side datasource for call executions within selected run
  const dataSource = useMemo(
    () => ({
      getRows: async (params) => {
        try {
          const { request } = params;
          const pageSize = request.endRow - request.startRow;
          const pageNumber = Math.floor(request.startRow / pageSize);

          const { data } = await queryClient.fetchQuery({
            queryKey: [
              "sim-call-executions",
              executionRunId,
              pageNumber,
              pageSize,
              serializedFilters,
            ],
            queryFn: () =>
              axios.get(endpoints.testExecutions.list(executionRunId), {
                params: {
                  page: pageNumber + 1,
                  limit: pageSize,
                  filters: serializedFilters,
                },
              }),
          });

          const rows = data?.results ?? [];
          const totalRows = data?.count ?? rows.length;
          const nextColumnOrder = data?.column_order ?? [];
          const nextSignature = JSON.stringify(
            nextColumnOrder.map((col) => [
              col?.id,
              col?.column_name,
              col?.type,
            ]),
          );
          if (nextSignature !== columnOrderSignatureRef.current) {
            columnOrderSignatureRef.current = nextSignature;
            setSimulationColumnOrder(nextColumnOrder);
          }

          params.success({
            rowData: rows,
            rowCount: totalRows,
          });

          const ctx = params.api.getGridOption("context") || {};
          params.api.setGridOption("context", {
            ...ctx,
            totalRowCount: totalRows,
          });
        } catch {
          params.fail();
        }
      },
    }),
    [executionRunId, queryClient, serializedFilters],
  );

  const columnDefs = useMemo(
    () => buildSimulationSelectorColumnDefs(simulationColumnOrder),
    [simulationColumnOrder],
  );
  const filterFields = useMemo(
    () => buildSimulationSelectorFilterFields(simulationColumnOrder),
    [simulationColumnOrder],
  );
  const filterFieldsById = useMemo(
    () => Object.fromEntries(filterFields.map((field) => [field.id, field])),
    [filterFields],
  );

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      filter: false,
      resizable: true,
      suppressHeaderMenuButton: true,
      suppressHeaderContextMenu: true,
      sortable: false,
    }),
    [],
  );

  const onGridReady = useCallback(
    (params) => {
      setGridApi(params.api);
      if (executionRunId) {
        params.api.setGridOption("serverSideDatasource", dataSource);
      }
    },
    [executionRunId, dataSource],
  );

  // Refresh datasource when execution run changes
  useEffect(() => {
    if (gridApi && executionRunId) {
      gridApi.setGridOption("serverSideDatasource", dataSource);
    }
  }, [executionRunId, gridApi, dataSource]);

  const clearSelection = useCallback(() => {
    gridApi?.deselectAll?.();
    onSetSelection([]);
  }, [gridApi, onSetSelection]);

  const onSelectionChanged = useCallback(
    (event) => {
      const ids = [];
      event.api.forEachNode((node) => {
        if (node.isSelected() && node.data?.id) {
          ids.push(node.data.id);
        }
      });
      onSetSelection(ids);
    },
    [onSetSelection],
  );

  const handleTestChange = (e) => {
    setTestId(e.target.value);
    setExecutionRunId("");
    columnOrderSignatureRef.current = "";
    setSimulationColumnOrder([]);
    setFilters([{ ...simulationDefaultFilterBase, id: getRandomId() }]);
    setFilterAnchorEl(null);
    setFilterOpen(false);
    onSetSelection([]);
  };

  const handleExecutionRunChange = (e) => {
    setExecutionRunId(e.target.value);
    columnOrderSignatureRef.current = "";
    setSimulationColumnOrder([]);
    onSetSelection([]);
  };

  const isTestsLoading = isFetchingTests && tests.length === 0;
  const isExecutionListLoading =
    isExecutionRunsLoading || (isExecutionRunsFetching && !executionRuns);
  const isFilterApplied = validatedFilters.length > 0;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        overflow: "hidden",
      }}
    >
      {/* Test picker + Execution run picker */}
      <Box
        sx={{
          py: 2,
          display: "flex",
          alignItems: "start",
          gap: 2,
          flexShrink: 0,
          flexWrap: "wrap",
        }}
      >
        <TextField
          select
          size="small"
          label="Test"
          value={testId}
          onChange={handleTestChange}
          sx={sourcePickerSx(280)}
          required
          InputLabelProps={{ shrink: true }}
          InputProps={{
            endAdornment: <FieldLoadingAdornment loading={isTestsLoading} />,
          }}
          helperText={!testId ? "Required. Select a test to continue." : " "}
          SelectProps={{
            displayEmpty: true,
            renderValue: (v) => {
              if (!v) return "Choose a test";
              const t = tests.find((r) => r.id === v);
              return t?.name || v;
            },
            MenuProps: {
              PaperProps: {
                onScroll: handleTestsMenuScroll,
                style: { maxHeight: 300 },
              },
            },
          }}
        >
          <MenuItem value="" disabled>
            {isTestsLoading ? "Loading tests..." : "Choose a test"}
          </MenuItem>
          {isTestsLoading && (
            <MenuItem disabled>
              <CircularProgress size={14} sx={{ mr: 1 }} />
              Loading tests...
            </MenuItem>
          )}
          {tests.map((t) => (
            <MenuItem key={t.id} value={t.id} sx={{ maxWidth: 540 }}>
              <CustomTooltip
                size="small"
                arrow
                show
                type=""
                title={t.name}
                placement="top"
              >
                <Typography
                  variant="body2"
                  noWrap
                  sx={{
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    width: "100%",
                  }}
                >
                  {t.name}
                </Typography>
              </CustomTooltip>
            </MenuItem>
          ))}
          {isFetchingNextTestsPage && (
            <MenuItem disabled>
              <CircularProgress size={14} sx={{ mx: "auto" }} />
            </MenuItem>
          )}
        </TextField>

        {testId && (
          <TextField
            select
            size="small"
            label="Execution run"
            value={executionRunId}
            onChange={handleExecutionRunChange}
            sx={sourcePickerSx(280)}
            required
            InputLabelProps={{ shrink: true }}
            InputProps={{
              endAdornment: (
                <FieldLoadingAdornment loading={isExecutionListLoading} />
              ),
            }}
            helperText={
              !executionRunId
                ? "Required. Select an execution run to continue."
                : " "
            }
            SelectProps={{
              displayEmpty: true,
              renderValue: (v) => {
                if (!v) return "Choose an execution run";
                const run = (executionRuns || []).find((r) => r.id === v);
                return run ? formatExecutionRunLabel(run) : v;
              },
              MenuProps: {
                PaperProps: { style: { maxHeight: 300, overflowY: "auto" } },
              },
            }}
          >
            <MenuItem value="" disabled>
              {isExecutionListLoading
                ? "Loading execution runs..."
                : "Choose an execution run"}
            </MenuItem>
            {isExecutionListLoading && (
              <MenuItem disabled>
                <CircularProgress size={14} sx={{ mr: 1 }} />
                Loading execution runs...
              </MenuItem>
            )}
            {(executionRuns || []).map((run) => {
              const label = formatExecutionRunLabel(run);
              return (
                <MenuItem key={run.id} value={run.id} sx={{ maxWidth: 540 }}>
                  <CustomTooltip
                    size="small"
                    arrow
                    show
                    type=""
                    title={label}
                    placement="top"
                  >
                    <Typography
                      variant="body2"
                      noWrap
                      sx={{
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        width: "100%",
                      }}
                    >
                      {label}
                    </Typography>
                  </CustomTooltip>
                </MenuItem>
              );
            })}
          </TextField>
        )}

        {executionRunId && (
          <>
            <Box sx={{ flex: 1 }} />
            <IconButton
              ref={filterButtonRef}
              size="small"
              aria-label="Open simulation filters"
              onClick={() => {
                setFilterAnchorEl(filterButtonRef.current);
                setFilterOpen((value) => !value);
              }}
              sx={{
                border: "1px solid",
                borderColor: isFilterApplied ? "primary.main" : "divider",
                p: 0.75,
                bgcolor: (theme) =>
                  isFilterApplied
                    ? alpha(theme.palette.primary.main, 0.12)
                    : "transparent",
              }}
            >
              <SvgColor
                src="/assets/icons/action_buttons/ic_filter.svg"
                sx={{
                  width: 14,
                  height: 14,
                  color: isFilterApplied ? "primary.main" : "text.primary",
                }}
              />
            </IconButton>
          </>
        )}
      </Box>

      {executionRunId && (
        <TraceFilterPanel
          anchorEl={filterAnchorEl || filterButtonRef.current}
          open={filterOpen}
          onClose={() => setFilterOpen(false)}
          currentFilters={validatedFilters.map((filter) =>
            apiFilterToPanel(filter, filterFieldsById),
          )}
          onApply={(newPanelFilters) => {
            const nextFilters = (newPanelFilters || [])
              .map(panelFilterToApi)
              .filter(apiFilterHasValue);
            setFilters(
              nextFilters.length
                ? nextFilters.map((filter) => ({
                    ...filter,
                    id: getRandomId(),
                  }))
                : [{ ...simulationDefaultFilterBase, id: getRandomId() }],
            );
            clearSelection();
          }}
          properties={filterFields}
          source="simulation"
          showAi={false}
          showQueryTab={false}
          categories={SIMULATION_FILTER_CATEGORIES}
          panelWidth={560}
        />
      )}

      {executionRunId && (
        <FilterChips
          extraFilters={validatedFilters || []}
          onAddFilter={(anchorEl) => {
            setFilterAnchorEl(anchorEl || filterButtonRef.current);
            setFilterOpen(true);
          }}
          onChipClick={(_index, anchorEl) => {
            setFilterAnchorEl(anchorEl || filterButtonRef.current);
            setFilterOpen(true);
          }}
          onRemoveFilter={(index) => {
            setFilterAnchorEl(null);
            const snakeFilters = validatedFilters || [];
            const target = snakeFilters[index];
            if (!target) return;
            setFilters((prev) => {
              const nextFilters = prev.filter((filter) => {
                const colMatches = filter?.column_id === target.column_id;
                const opMatches =
                  filter?.filter_config?.filter_op ===
                  target?.filter_config?.filter_op;
                return !(colMatches && opMatches);
              });
              return nextFilters.length
                ? nextFilters
                : [{ ...simulationDefaultFilterBase, id: getRandomId() }];
            });
            clearSelection();
          }}
          onClearAll={() => {
            setFilterAnchorEl(null);
            setFilters([{ ...simulationDefaultFilterBase, id: getRandomId() }]);
            setFilterOpen(false);
            clearSelection();
          }}
        />
      )}

      {/* Empty state */}
      {!testId && (
        <SelectorEmptyState
          loading={isTestsLoading}
          loadingLabel="Loading tests..."
          title="Select a test"
          description="Choose a test from the dropdown above, then select an execution run."
          requiredLabel="Test"
        />
      )}

      {testId && !executionRunId && (
        <SelectorEmptyState
          loading={isExecutionListLoading}
          loadingLabel="Loading execution runs..."
          title="Select an execution run"
          description="Choose an execution run to view its calls and chats."
          requiredLabel="Execution run"
        />
      )}

      {/* AG Grid – call executions within selected run */}
      {executionRunId && (
        <Box
          sx={{
            flex: 1,
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
          }}
        >
          <Box sx={{ flex: 1, position: "relative" }}>
            <AgGridReact
              ref={gridRef}
              className="clean-data-table"
              theme={agTheme}
              rowHeight={ROW_HEIGHT.twoLine}
              columnDefs={columnDefs}
              defaultColDef={defaultColDef}
              rowSelection={{ mode: "multiRow" }}
              pagination={false}
              cacheBlockSize={SIMULATION_ROWS_LIMIT}
              maxBlocksInCache={3}
              rowBuffer={3}
              suppressServerSideFullWidthLoadingRow
              serverSideInitialRowCount={10}
              rowModelType="serverSide"
              onGridReady={onGridReady}
              onSelectionChanged={onSelectionChanged}
              getRowId={(d) => d?.data?.id}
              animateRows={false}
              blockLoadDebounceMillis={300}
            />
          </Box>
          <StatusBar api={gridApi} />
        </Box>
      )}
    </Box>
  );
}

SimulationSelector.propTypes = {
  onSetSelection: PropTypes.func.isRequired,
};
