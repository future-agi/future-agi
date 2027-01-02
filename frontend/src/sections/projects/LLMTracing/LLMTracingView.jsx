import { dateRangeText } from "src/components/custom-datepicker/dateRange";
import ConflictDialog from "src/components/observe-tabs/ConflictDialog";
import { useTabStore } from "./tabStore";
import { savedViewStorageKeys } from "./savedViewStorage";
import {
  Alert,
  Checkbox,
  Badge,
  Box,
  Button,
  Chip,
  Divider,
  MenuItem,
  Popover,
  Tab,
  Tabs,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import _ from "lodash";
import PropTypes from "prop-types";
import React, {
  lazy,
  Suspense,
  useCallback,
  useDeferredValue,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import Iconify from "src/components/iconify";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import FilterErrorBoundary from "src/components/ComplexFilter/FilterErrorBoundary";
import { getRandomId, getUniqueColorPalette } from "src/utils/utils";
import {
  ATTRIBUTE_KEY_BUDGET,
  buildApiFilterFromPanelRow,
  hydrateStoredFilterList,
} from "src/api/contracts/filter-contract";
import { INTERACTIVE_TABLE_PAGE_SIZE } from "src/config/runtime_limits";
import { carryUserDetailDateWindow } from "../UsersView/CrossProjectUserDetailPage/userDetailDateWindow";

/**
 * Converts graph selections to filter format compatible with the backend API.
 * @param {Array} selectedGraphEvals - Array of selected eval objects
 * @param {Object} selectedGraphAttributes - Object mapping eval id to selected value
 * @param {Array} columns - Column config with reverse output info
 * @returns {Array} Array of filters in the same format as drawer filters
 */
const convertGraphSelectionsToFilters = (
  selectedGraphEvals,
  selectedGraphAttributes,
  columns = [],
) => {
  if (
    !selectedGraphEvals ||
    selectedGraphEvals.length === 0 ||
    !selectedGraphAttributes
  ) {
    return [];
  }

  const filters = [];

  selectedGraphEvals.forEach((evalItem) => {
    if (!evalItem || !evalItem.id) return;

    const selectedValue = selectedGraphAttributes[evalItem.id];
    // Skip if no value is selected (null, undefined)
    if (selectedValue === null || selectedValue === undefined) return;

    // Handle number filters with custom operators
    if (selectedValue?._numberFilter) {
      const { operator, value, value2 } = selectedValue;
      // Skip if no value entered yet
      if (!value && value !== 0) return;

      // For between operators, require both values
      const isBetweenOp = ["between", "not_between"].includes(operator);
      if (isBetweenOp && !value2 && value2 !== 0) return;

      // Convert to percentage values (divide by 100) for backend
      const filterValue = isBetweenOp
        ? [parseFloat(value) / 100, parseFloat(value2) / 100]
        : parseFloat(value) / 100;

      filters.push(
        buildApiFilterFromPanelRow({
          field: String(evalItem.id),
          fieldType: "number",
          operator,
          value: filterValue,
        }),
      );
      return;
    }

    const columnConfig = columns.find(
      (col) => col.id === String(evalItem.id) || col.id === evalItem.id,
    );
    const isReversed = columnConfig?.reverseOutput === true;

    let filterValue;
    let filterType = "number";

    const evalOutputType = evalItem.output_type ?? evalItem.outputType;
    // Handle Pass/Fail (boolean) type
    if (evalOutputType === "Pass/Fail" || typeof selectedValue === "boolean") {
      // For Pass/Fail: Passed = 0, Failed = 100 (reversed for reversed evals)
      if (isReversed) {
        filterValue = selectedValue === true ? 0 : 100;
      } else {
        filterValue = selectedValue === true ? 100 : 0;
      }
    } else if (evalOutputType === "score") {
      // For score type, use the value directly
      filterValue = selectedValue;
    } else if (evalOutputType === "choices") {
      filterValue = selectedValue;
      filterType = "categorical";
    } else {
      // Default: use value as-is
      filterValue = selectedValue;
    }

    filters.push(
      buildApiFilterFromPanelRow({
        field: String(evalItem.id),
        fieldType: filterType,
        operator: "equals",
        value: filterValue,
      }),
    );
  });

  return filters;
};
import { ShowComponent } from "src/components/show";
import { useQueryClient } from "@tanstack/react-query";
import { observePresetDateFilter } from "../timeWindowPresets";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { Helmet } from "react-helmet-async";
import {
  getFilterExtraProperties,
  getSystemMetricFilterDefinition,
} from "src/utils/prototypeObserveUtils";
import { useObserveHeader } from "src/sections/project/context/ObserveHeaderContext";
import {
  displayTemplatesEqual,
  normalizeDisplayTemplate,
} from "./traceDisplayTemplate";
import { useParams, useNavigate } from "react-router";
import axios, { endpoints } from "src/utils/axios";

import { PROJECT_SOURCE } from "src/utils/constants";
import {
  OBSERVE_LIST_REFRESH_EVENT,
  OBSERVE_PAGE_CHANGED_EVENT,
} from "../observeEvents";
import TraceCompareDrawer, {
  parseCompareTraces,
  serializeCompareTraces,
} from "./TraceCompareDrawer";
import { askLink, insightsReportLink } from "../observeHandoff";
import { viewSeed } from "../observeScope";
import { useLLMTracingFilters } from "./useLLMTracingFilters";
import {
  isTraceListProjectReady,
  resolveEffectiveProjectSource,
  resolveTraceListSources,
} from "./projectSourceMode";
import {
  readRememberedProjectSource,
  rememberProjectSource,
} from "./projectSourceHint";
import { canonicalObserveViewMode } from "./viewMode";
import {
  generateObserveTraceFilterDefinition,
  generateSpanObserveFilterDefinition,
  FILTER_FOR_ERRORS,
  FILTER_FOR_NON_ANNOTATED,
  FILTER_FOR_HAS_EVAL,
  OBSERVE_LINK_FILTER_PARAM,
  toBackendFilters,
} from "./common";
import {
  applySavedColumns,
  restampColumns,
  columnStateToHideMap,
  reorderColumns,
  isColumnVisibilityDirty,
  isColumnOrderDirty,
} from "./savedViewColumns";
import {
  addCustomColumnsToTab,
  clearSavedViewCustomColumns,
  clearSavedColumnHydrationRefs,
  createInitialTracingColumns,
  getCanonicalColumnSnapshot,
  getCustomColumnsByTab as selectCustomColumnsByTab,
  mergeAuthoritativeNonCustomColumns,
  mergeColumnsWithAuthoritativeConfig,
  removeCustomColumnsFromTab,
  resetColumnsForTab,
  restoreCanonicalColumnVisibility,
  SKILL_SPAN_COLUMNS,
  SKILL_TRACE_COLUMNS,
  SPAN_BUILT_IN_COLUMNS,
  TRACE_BUILT_IN_COLUMNS,
  withDefaultSkillsColumn,
} from "./defaultColumns";
import TracingControls from "./TracingControls";
import ObserveToolbar from "./ObserveToolbar";
import {
  inputOutputSearchValue,
  replaceInputOutputSearch,
} from "./inputOutputSearch";
import {
  combineGraphFilters,
  createAgentNodeClickHandler,
  resolveAgentGraphProjectScopes,
  selectPanelGraphFilters,
  singleProjectIdFromFilters,
} from "./GraphSection/graphFilterUtils";
import { buildAddEvalsDraft } from "./buildAddEvalsDraft";
import { getObservePaneTabLabel } from "./observePaneTabLabels";
import SelectAllBanner from "./SelectAllBanner";
import {
  getCurrentPageInfo,
  getCurrentPageSelectedNodes,
  pageSelectedRowIds,
} from "./selectAllBannerHelpers";
import { getSelectionCountState } from "./listTotalMetadata";
import { spanSourceIdsFromPhysicalRowIds } from "./spanPhysicalIdentity";
import DeleteTracesDialog from "src/components/traceDetail/DeleteTracesDialog";
import {
  traceListDeleteActions,
  useCanDeleteTraces,
} from "src/components/traceDetail/traceDelete";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import { gateObserveWriteActions } from "./bulkActionPermissions";
import {
  traceIdsFromGridRowIds,
  traceRefsFromGridRowIds,
} from "./traceGridRowId";
import { getRequestedTraceAttributeKeys } from "./traceAttributeRequest";
import { normalizeVoiceCallSavedFilters } from "./voiceCallFilterFields";
import {
  removeExtraFiltersAndSyncStorage,
  serializeTraceFiltersForPersistence,
} from "./filter_persistence";
import useProjectFilterField from "../UsersView/useProjectFilterField";
import FilterChips from "./FilterChips";
import TopicFilterBar from "src/sections/topics/explore/TopicFilterBar";
import { useObserveTopicColumn } from "src/sections/topics/explore/observe/useObserveTopicColumn";
import {
  TOPIC_COLUMN_ID,
  splitTopicVisibility,
  topicColumnEntry,
  withTopicOfList,
  withoutTopicColumn,
} from "src/sections/topics/explore/observe/observeTopicColumn";
import { readTopicFilter } from "src/sections/topics/explore/topicSessionsLink";
import {
  callPageMetadata,
  setTopicFilterMeta,
  topicParamOf,
  useTopicFilterMeta,
} from "src/sections/topics/explore/topicFilterStore";
import {
  OBSERVE_SKILL_COPY,
  filterPanelDateFilter,
  filtersSignature,
  hasSkillFilter,
  hydrateFiltersWithSkills,
  observeRange,
  parseLinkSort,
  parseSkillSource,
  reconcileSkillItems,
  validateSkillGroups,
} from "./skillFilters";
import { formatDate } from "src/utils/report-utils";
import { useSkillTracesEnabled } from "src/sections/skills/runtime/skillTracesFlag";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useIsObserveViewer } from "../utils/observeAccess";
import {
  OBSERVE_LINK_SORT_PARAM,
  SKILL_SOURCE_PARAM,
} from "src/sections/skills/utils/traces";
import { useDashboardFilterValues } from "src/hooks/useDashboards";
import {
  getPickerOptionLabel,
  getPickerOptionSecondaryLabel,
  getPickerOptionValue,
} from "./filterValuePickerUtils";
import CustomColumnDialog from "./CustomColumnDialog";
import SvgColor from "src/components/svg-color";
import { ObserveIconButton } from "../SharedComponents";
import { useGetProjectDetails } from "src/api/project/project-detail";
import logger from "src/utils/logger";
import { useTestDetailSideDrawerStoreShallow } from "src/sections/test-detail/states";
import TotalRowsStatusBar from "src/sections/develop-detail/Common/TotalRowsStatusBar";
import CustomTooltip from "src/components/tooltip";
import {
  resetSpanGridStore,
  resetTraceGridStore,
  useLLMTracingStoreShallow,
  useSpanGridStoreShallow,
  useTraceGridStoreShallow,
} from "./states";
import { LoadingButton } from "@mui/lab";
// import ReplayTraces from "./ReplayTraces";
import {
  useReplaySessionsStoreShallow,
  useSessionsGridStore,
} from "../SessionsView/ReplaySessions/store";
import { REPLAY_MODULES } from "../SessionsView/ReplaySessions/configurations";
import {
  REPLAY_ACTION_ID,
  REPLAY_TYPES,
} from "../SessionsView/ReplaySessions/constants";
import {
  REPLAY_VIEWER_REASON,
  withoutReplayForRestrictedOrgs,
  withReplayLockedForViewers,
} from "../SessionsView/ReplaySessions/replayAccess";
import lazyWithRetry from "src/utils/lazyWithRetry";
import loadCallLogsGrid from "./loadCallLogsGrid";
import {
  EVIDENCE_ACTION_ID,
  EVIDENCE_COPY,
} from "src/sections/simulate/environments/evidence/evidence.constants";
import { HANDOFF_COPY } from "src/sections/simulate/environments/evidence/reviewCopy";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { observeSelection } from "src/api/simulate-environments/evidenceReview";
import { useRestrictSimulateToEnvironments } from "src/hooks/useRestrictSimulateToEnvironments";
import { dateFilterEqual, filtersContentEqual } from "../saved-view-utils";
import { useCreateReplaySessions } from "src/api/project/replay-sessions";
import { enqueueSnackbar } from "notistack";
import { useAnnotationGridRefresh } from "./useAnnotationGridRefresh";
import { useSpanAnnotationSave } from "./useSpanAnnotationSave";
import {
  useUpdateSavedView,
  useGetWorkspaceSavedViews,
  useRefreshSavedViews,
  classifySavedViewError,
  removeSavedViewFromCache,
  useUpdateWorkspaceSavedView,
  useGetSavedViews,
} from "src/api/project/saved-views";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import { getDefaultDateRangeForMode } from "../dateRangeDefaults";
import { useCursorAttributeInventory } from "./useCursorAttributeInventory";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { isGridApiLive, withLiveGridApi } from "src/utils/gridApi";

const USER_DETAIL_TAB_TYPE = "user_detail";
const getLiveGridRefApi = (gridRef) => {
  const api = gridRef?.current?.api;
  return isGridApiLive(api) ? api : null;
};
const withGridRefApi = (gridRef, callback) =>
  withLiveGridApi(getLiveGridRefApi(gridRef), callback);
const deselectGridRef = (gridRef) => {
  withGridRefApi(gridRef, (api) => api.deselectAll?.());
  // Notify TraceGrid and SpanGrid so they also clear their local header
  // `selectedAll` state (otherwise the next header click deselects instead).
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("observe-reset-selection"));
  }
};
const refreshGridRef = (gridRef, options) =>
  withGridRefApi(gridRef, (api) => api.refreshServerSide?.(options));

// Eagerly load the trace grid (always visible)
import TraceGrid from "./TraceGrid";
import { supportsRuntimeLatencySort } from "./usageSort";
import SpanGrid from "./SpanGrid";
import {
  startObserveDateRangeTimer,
  startObserveFilterTimer,
} from "./observeActionTimers";
import { useAgentGraph } from "src/api/project/agent-graph";
import CustomDateRangePicker from "src/components/custom-datepicker/DatePicker";
import ContentSkeleton from "src/components/content-skeleton";

// Lazy load graph components — only loaded when viewMode changes
const PrimaryGraph = lazy(() => import("./GraphSection/PrimaryGraph"));
// Skill traces (SKILL-TRACES §7.1) load only when the skillTraces flag is on
// and a skill link or filter is present, so Observe pays nothing otherwise.
const SkillSourceBar = lazy(() => import("./SkillSourceBar"));
const SkillFilterLabelsProbe = lazy(() =>
  import("./SkillSourceBar").then((module) => ({
    default: module.SkillFilterLabelsProbe,
  })),
);
const SkillCohortStrip = lazy(() => import("./SkillCohortStrip"));
const AgentGraph = lazy(() => import("./GraphSection/AgentGraph"));
const AgentPath = lazy(() => import("./GraphSection/AgentPath"));

const AgentVisualizationProjectScopePrompt = () => (
  <Box
    sx={{
      display: "flex",
      justifyContent: "center",
      alignItems: "center",
      height: "100%",
      minHeight: 80,
      color: "text.disabled",
    }}
  >
    <Typography role="status" variant="body2" sx={{ fontSize: 11 }}>
      Select a project filter to use agent visualizations
    </Typography>
  </Box>
);

/**
 * A compare graph owns its own project scope in cross-project user detail.
 * The query remains disabled and the empty graph stays hidden until that
 * project resolves.
 */
export const CompareAgentGraph = ({
  projectId,
  filters,
  topic,
  observeType,
  onNodeClick,
}) => {
  const skillTracesEnabled = useSkillTracesEnabled();
  const hasProjectScope = Boolean(projectId);
  const skillFilterBlocked = !skillTracesEnabled && hasSkillFilter(filters);
  const { data, isLoading, isError, refusal, pollingPaused } = useAgentGraph(
    projectId,
    filters,
    {
      enabled: hasProjectScope && !skillFilterBlocked,
      topic,
      observeType,
    },
  );

  if (!hasProjectScope) {
    return (
      <Box sx={{ height: 220 }}>
        <AgentVisualizationProjectScopePrompt />
      </Box>
    );
  }

  return (
    <Box sx={{ height: 220 }}>
      <AgentGraph
        data={data}
        isLoading={isLoading}
        isError={isError}
        refusal={refusal}
        pollingPaused={pollingPaused}
        onNodeClick={onNodeClick}
      />
    </Box>
  );
};

CompareAgentGraph.propTypes = {
  projectId: PropTypes.string,
  filters: PropTypes.arrayOf(PropTypes.object),
  topic: PropTypes.string,
  observeType: PropTypes.oneOf(["span"]),
  onNodeClick: PropTypes.func,
};

// Lazy load conditionally rendered components (modals, drawers)
const ObserveHandoff = lazyWithRetry(
  () => import("src/sections/simulate/environments/evidence/ObserveHandoff"),
);
const CallLogsGrid = lazy(loadCallLogsGrid);
const AddDataset = lazy(
  () => import("src/components/traceDetailDrawer/addToDataset/add-dataset"),
);
const AddTagsPopover = lazy(
  () => import("src/components/traceDetail/AddTagsPopover"),
);
const AddToQueueDialog = lazy(
  () =>
    import("src/sections/annotations/queues/components/add-to-queue-dialog"),
);
const AnnotateDrawer = lazy(
  () => import("src/components/traceDetailDrawer/AnnotateDrawer"),
);
const ColumnConfigureDropDown = lazy(
  () =>
    import(
      "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown"
    ),
);

// Loading fallback component
const ComponentLoader = () => (
  <Box
    sx={{
      display: "flex",
      justifyContent: "center",
      alignItems: "center",
      minHeight: 200,
    }}
  >
    <ContentSkeleton variant="panel" />
  </Box>
);

// The span list accepts structured filters. The top-level bookmarked flag
// belongs to the trace list only.
const BOOKMARKED_TRACE_FILTER = {
  column_id: "trace_bookmarked",
  filter_config: {
    filter_type: "boolean",
    filter_op: "equals",
    filter_value: true,
  },
};

const defaultFilterBase = {
  column_id: "",
  filter_config: {
    filter_type: "",
    filter_op: "",
    filter_value: "",
  },
};
const getDefaultFilter = () => {
  return [{ ...defaultFilterBase, id: getRandomId() }];
};

const COMPARE_DATE_OPTIONS = [
  { key: "Today", label: "Today" },
  { key: "Yesterday", label: "Yesterday" },
  { key: "7D", label: "Past 7D" },
  { key: "30D", label: "Past 30D" },
  { key: "3M", label: "Past 3M" },
  { key: "6M", label: "Past 6M" },
  { key: "12M", label: "Past 12M" },
  { key: "Custom", label: "Custom range" },
];

const comparePillSx = {
  textTransform: "none",
  fontWeight: 500,
  fontSize: 11,
  fontFamily: "'IBM Plex Sans', sans-serif",
  height: 26,
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "4px",
  color: "text.primary",
  bgcolor: "background.paper",
  px: 1,
  "&:hover": { bgcolor: "background.neutral", borderColor: "text.disabled" },
};

// Header row for agent graph/path in compare mode: [A/B badge] [label] [date pill] [filter pill] + inline chips
export const CompareGraphHeader = ({
  compareType,
  dateFilter,
  setDateFilter,
  onFilterToggle,
  hasActiveFilter,
  extraFilters,
  onRemoveFilter,
  onClearFilters,
  fieldLabelMap,
}) => {
  const [dateAnchor, setDateAnchor] = useState(null);
  const [customDateOpen, setCustomDateOpen] = useState(false);
  const dateButtonRef = useRef(null);

  const handleDateOptionChange = (option) => {
    setDateAnchor(null);
    if (!setDateFilter) return;
    if (option === "Custom") {
      setCustomDateOpen(true);
      return;
    }
    // One shared window per preset: hour-floored start, next-midnight end,
    // identical to the default load (see observePresetDateFilter).
    const filter = observePresetDateFilter(option);
    if (filter)
      setDateFilter((prev) => ({
        ...prev,
        dateFilter: filter,
        dateOption: option,
      }));
  };

  const paletteIndex = compareType === "primary" ? 1 : 3;
  const label = compareType === "primary" ? "Primary" : "Compare";

  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1 }}>
      <Box
        sx={() => {
          const { tagBackground: bg, tagForeground: text } =
            getUniqueColorPalette(paletteIndex);
          return {
            width: 24,
            height: 25,
            borderRadius: "4px",
            backgroundColor: bg,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            fontSize: 11,
            fontWeight: 600,
            color: text,
          };
        }}
      >
        {compareType === "primary" ? "A" : "B"}
      </Box>
      <Typography sx={{ fontSize: 11, fontWeight: 600 }}>{label}</Typography>
      <Button
        ref={dateButtonRef}
        variant="outlined"
        size="small"
        startIcon={<Iconify icon="solar:calendar-linear" width={14} />}
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
        onClick={(e) => setDateAnchor(e.currentTarget)}
        sx={comparePillSx}
      >
        {dateFilter?.dateOption || "Past 7D"}
      </Button>
      <Popover
        open={Boolean(dateAnchor)}
        anchorEl={dateAnchor}
        onClose={() => setDateAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: { sx: { mt: 0.5, borderRadius: "8px", minWidth: 200 } },
        }}
      >
        {COMPARE_DATE_OPTIONS.map((opt) => (
          <MenuItem
            key={opt.key}
            selected={dateFilter?.dateOption === opt.key}
            onClick={() => handleDateOptionChange(opt.key)}
            sx={{ py: 0.75 }}
          >
            {opt.label}
          </MenuItem>
        ))}
      </Popover>
      <CustomDateRangePicker
        open={customDateOpen}
        onClose={() => setCustomDateOpen(false)}
        anchorEl={dateButtonRef.current}
        value={dateFilter?.dateFilter}
        setDateFilter={(range) => {
          setDateFilter?.((prev) => ({
            ...prev,
            dateFilter: range,
            dateOption: "Custom",
          }));
          setCustomDateOpen(false);
        }}
        setDateOption={() => {}}
      />
      {onFilterToggle && (
        <Button
          variant="outlined"
          size="small"
          startIcon={
            hasActiveFilter ? (
              <Badge variant="dot" color="error" overlap="circular">
                <Iconify icon="solar:filter-linear" width={14} />
              </Badge>
            ) : (
              <Iconify icon="solar:filter-linear" width={14} />
            )
          }
          onClick={(e) => onFilterToggle(e)}
          sx={comparePillSx}
        >
          Filter
        </Button>
      )}
      {/* Inline filter chips */}
      {extraFilters?.length > 0 && (
        <Box sx={{ display: "flex", alignItems: "center", gap: 0.5, ml: 1 }}>
          {extraFilters.map((f, idx) => {
            const field = f?.column_id;
            const op = f?.filter_config?.filter_op || "";
            const val = f?.filter_config?.filter_value;
            const valueMap = fieldLabelMap?.[field];
            const resolveValue = (v) => {
              const key = String(v ?? "");
              return valueMap?.[key] ?? key;
            };
            const opLabel =
              {
                equals: "is",
                not_equals: "is not",
                is: "is",
                is_not: "is not",
                in: "is",
                not_in: "is not",
                contains: "contains",
                not_contains: "not contains",
                starts_with: "starts with",
                ends_with: "ends with",
                equal_to: "equals",
                not_equal_to: "not equal",
                greater_than: "greater than",
                greater_than_or_equal: "greater than or equals",
                less_than: "less than",
                less_than_or_equal: "less than or equals",
                between: "between",
                not_between: "not between",
              }[op] || op;
            const valueStr = Array.isArray(val)
              ? val.map(resolveValue).join(", ")
              : resolveValue(val);
            if (!field) return null;
            return (
              <Chip
                key={idx}
                size="small"
                onDelete={() => onRemoveFilter(idx)}
                label={
                  <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                    <Typography
                      variant="caption"
                      sx={{ color: "text.secondary" }}
                    >
                      {(() => {
                        if (f.display_name) return f.display_name;
                        // `_.startCase` on a UUID mangles it into spaced
                        // chunks; fall back to a short-id label instead
                        // so chips stay distinguishable.
                        const UUID_RE =
                          /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
                        return UUID_RE.test(field)
                          ? `Column ${String(field).slice(0, 8)}`
                          : _.startCase(field);
                      })()}
                    </Typography>
                    <Typography
                      variant="caption"
                      sx={{ color: "text.disabled" }}
                    >
                      {opLabel}
                    </Typography>
                    <Typography
                      variant="caption"
                      fontWeight={600}
                      sx={{
                        color: "text.primary",
                      }}
                    >
                      {valueStr}
                    </Typography>
                  </Box>
                }
                sx={{
                  bgcolor: "action.hover",
                  border: "1px solid",
                  borderColor: "divider",
                  transition: (theme) =>
                    theme.transitions.create(
                      ["background-color", "border-color"],
                      {
                        duration: theme.transitions.duration.shortest,
                      },
                    ),
                  "&:hover": {
                    bgcolor: "action.selected",
                    borderColor: "text.disabled",
                  },
                  "& .MuiChip-label": { px: 0.5 },
                  "& .MuiChip-deleteIcon": {
                    color: "text.disabled",
                    "&:hover": { color: "text.secondary" },
                  },
                }}
              />
            );
          })}
          <Button
            size="small"
            onClick={onClearFilters}
            sx={{
              color: "text.disabled",
              minWidth: "auto",
              p: 0,
            }}
          >
            Clear
          </Button>
        </Box>
      )}
    </Box>
  );
};

CompareGraphHeader.propTypes = {
  compareType: PropTypes.oneOf(["primary", "compare"]).isRequired,
  dateFilter: PropTypes.object,
  setDateFilter: PropTypes.func,
  onFilterToggle: PropTypes.func,
  hasActiveFilter: PropTypes.bool,
  extraFilters: PropTypes.array,
  onRemoveFilter: PropTypes.func,
  onClearFilters: PropTypes.func,
  fieldLabelMap: PropTypes.object,
};

const DEFAULT_DISPLAY_CONFIG = {
  viewMode: "graph",
  cellHeight: "Short",
  showErrors: false,
  showNonAnnotated: false,
  showCompare: false,
  hasEvalFilter: false,
  customColumns: [],
};

// The view's tab slot from its columnState name column — selectedTab lags
// activeViewConfig on a cross-type switch, so don't key off it.
const slotKeyFromColumnState = (columnState, fallbackSlotKey) => {
  const ids = (Array.isArray(columnState) ? columnState : []).map(
    (c) => c?.colId,
  );
  if (ids.includes("span_name")) return "primary-spans";
  if (ids.includes("trace_name")) return "primary-trace";
  return fallbackSlotKey;
};

// The saved-view id in the URL's tab key (`userTab` in user mode), or null off
// a saved view. Reads window.location, which history.replaceState updates
// synchronously. A bare "view-" returns "" (a saved-view tab with no id);
// callers keep their own rule for that case, so don't coerce it to null.
const readActiveViewTabId = (isUserMode) => {
  const params = new URLSearchParams(window.location.search);
  const tab = params.get(isUserMode ? "userTab" : "tab");
  return tab?.startsWith("view-") ? tab.replace("view-", "") : null;
};

// The chip scope a deep link carries (OBSERVE_LINK_FILTER_PARAM), hydrated
// once on arrival. A link from a skill surface must land on exactly the traces
// its number counted, so if any of its SKILL items can't be read, none of its
// filters apply (`rejected` > 0, `rows` empty). Null when there is no link
// scope: no param, a saved-view tab with an id (readActiveViewTabId; it loads
// its own filters), or a link that can't be parsed — a hand-edited or
// truncated link leaves the list unscoped rather than breaking the page.
const readObserveLinkSeed = (isUserMode) => {
  try {
    if (readActiveViewTabId(isUserMode)) return null;
    const params = new URLSearchParams(window.location.search);
    const raw = params.get(OBSERVE_LINK_FILTER_PARAM);
    if (!raw) return null;
    // Ids come from the link's position, not getRandomId: React can run this
    // initializer again (a render that suspends before mounting is discarded),
    // and fresh random ids would change the trace list's request key.
    let nextLinkRow = 0;
    return hydrateFiltersWithSkills(JSON.parse(raw), {
      createId: () => `observe-link-${nextLinkRow++}`,
      hydrateOthers: hydrateStoredFilterList,
      grain: "trace",
      strict: true,
    });
  } catch {
    return null;
  }
};

const LLMTracingView = ({ mode = "project", userIdForUserMode = null }) => {
  const restrictSimulateToEnvironments = useRestrictSimulateToEnvironments();
  const isUserMode = mode === "user";
  const { currentWorkspaceId } = useWorkspace();
  const { role, user } = useAuthContext();
  const navigate = useNavigate();
  const [selectedGraph, setSelectedGraph] = useUrlState(
    "selectedGraph",
    "primary",
  );
  const [hasEvalFilter, setHasEvalFilter] = useUrlState("hasEvalFilter", false);
  const [selectedTab, setSelectedTab] = useUrlState("selectedTab", "trace");
  const [autoSizeAllCols, setAutoSizeAllCols] = useState(false);
  const [cellHeight, setCellHeight] = useUrlState("cellHeight", "Short");
  const [showErrors, setShowErrors] = useUrlState("showErrors", false);
  const [showNonAnnotated, setShowNonAnnotated] = useUrlState(
    "showNonAnnotated",
    false,
  );
  const [bookmarkedOnly, setBookmarkedOnly] = useUrlState("bookmarked", false);
  const [showCompare, setShowCompare] = useUrlState("showCompare", false);
  const [compareTracesParam, setCompareTracesParam, removeCompareTracesParam] =
    useUrlState("compareTraces", "");
  const isTraceCompareOpen = Boolean(compareTracesParam);
  const [excludeSimulationCalls, setExcludeSimulationCalls] = useUrlState(
    "remove_simulation_calls",
  );
  const [openColumnConfigure, setOpenColumnConfigure] = useState(false);
  const [columnConfigureAnchor, setColumnConfigureAnchor] = useState(null);
  const [openAddDataset, setOpenAddDataset] = useState(false);
  const [tagsAnchorEl, setTagsAnchorEl] = useState(null);
  const [tagsBulkItems, setTagsBulkItems] = useState([]);
  const [tagsFetching, setTagsFetching] = useState(false);
  const [queueAnchorEl, setQueueAnchorEl] = useState(null);
  // Filter-mode selection opt-in — one flag per grid. When
  // true, the Actions → Add-to-queue flow POSTs `{selection: {mode:
  // "filter", source_type, ...}}` to the backend (see bulk-select
  // revamp Phases 2 + 4) instead of an enumerated item list. The
  // matching banner is shown only while the grid's `selectAll` is true
  // and the corresponding flag is false.
  const [filterSelectionMode, setFilterSelectionMode] = useState(false); // trace tab
  const [spanFilterOptIn, setSpanFilterSelectionMode] = useState(false);
  const spanFilterSelectionMode = spanFilterOptIn && !bookmarkedOnly;
  // Simulator CallLogsGrid has its own client-side selection (paginated,
  // no ag-grid server-side inverted-select-all). Banner visibility keys
  // off `simCallMeta.isAllOnPageSelected && totalCount > pageLimit`.
  const [simCallFilterSelectionMode, setSimCallFilterSelectionMode] =
    useState(false);
  const [simCallMeta, setSimCallMeta] = useState({
    selectedCount: 0,
    unavailableSelectedCount: 0,
    isAllOnPageSelected: false,
    currentPageSize: 0,
    totalPages: 1,
    pageLimit: 25,
    totalMatchingIsLowerBound: false,
  });
  const [openAnnotateDrawer, setOpenAnnotateDrawer] = useState(false);
  const canDeleteTraces = useCanDeleteTraces();
  const { canEdit: canEditObserve } = useObserveProjectPermissions();
  // The trace ids the delete dialog confirms. They stay set while the dialog
  // closes, so its text does not change during the close.
  const [deleteTraceIds, setDeleteTraceIds] = useState([]);
  const [deleteTracesOpen, setDeleteTracesOpen] = useState(false);
  const [openCustomColumn, setOpenCustomColumn] = useState(false);
  // A link's chip scope seeds extraFilters synchronously, so the trace list's
  // first request already carries it. Seeding it from an effect left a first
  // render whose grid could start an unfiltered list; the hydrated rows (ids
  // included) are read once and reused by the link effect below, because new
  // ids would change the grid's request key and replace its datasource again.
  const [observeLinkSeed] = useState(() => readObserveLinkSeed(isUserMode));
  const [extraFilters, setExtraFiltersRaw] = useState(
    () => observeLinkSeed?.rows ?? [],
  );
  // A link from a skill surface (SKILL-TRACES §7.1 source bar, UX-02): its
  // source object and sort from the URL, the signature of the filters it
  // applied (the bar hides once the person edits them), and whether its
  // SKILL filters could be read at all.
  const skillTracesEnabled = useSkillTracesEnabled();
  // Names for Skill chips, resolved by SkillFilterLabelsProbe (mounted only
  // while the flag is on and a Skill filter is applied).
  const [skillFilterLabels, setSkillFilterLabels] = useState(null);
  const [skillLink, setSkillLink] = useState(() => {
    try {
      const params = new URLSearchParams(window.location.search);
      return {
        source: parseSkillSource(params.get(SKILL_SOURCE_PARAM)),
        sort: parseLinkSort(params.get(OBSERVE_LINK_SORT_PARAM)),
        signature: null,
        dateKey: null,
        unreadable: false,
      };
    } catch {
      return {
        source: null,
        sort: null,
        signature: null,
        dateKey: null,
        unreadable: false,
      };
    }
  });
  const [compareExtraFilters, setCompareExtraFiltersRaw] = useState([]);
  const [filterChipsSaved, setFilterChipsSaved] = useState(false);
  // Track which graph the filter panel targets in compare mode: "primary" | "compare"
  const [filterTarget, setFilterTarget] = useState("primary");
  const setExtraFilters = useCallback((val) => {
    setExtraFiltersRaw(val);
    setFilterChipsSaved(false);
  }, []);
  const setCompareExtraFilters = useCallback((val) => {
    setCompareExtraFiltersRaw(val);
    setFilterChipsSaved(false);
  }, []);
  // The filter panel rebuilds every item from its rows, which would drop a
  // SKILL item's correlation group and may change its operator. Restore the
  // items the person did not change (skillFilters.reconcileSkillItems).
  // Skill items that break a server group rule are not applied: the list
  // keeps its last valid filters and the person is told what to change.
  const applyReconciledFilters = useCallback(
    (previous, next, apply) => {
      const out = reconcileSkillItems(previous, next, {
        grain: selectedTab === "spans" ? "span" : "trace",
      });
      const check = validateSkillGroups(out || []);
      if (!check.ok) {
        enqueueSnackbar(
          OBSERVE_SKILL_COPY.invalidSkillFilter[check.reason] ||
            OBSERVE_SKILL_COPY.invalidSkillFilter.failed_group_column,
          { variant: "warning" },
        );
        return;
      }
      apply(out);
    },
    [selectedTab],
  );
  const applyPanelExtraFilters = useCallback(
    (next) => applyReconciledFilters(extraFilters, next, setExtraFilters),
    [applyReconciledFilters, extraFilters, setExtraFilters],
  );
  const applyPanelCompareExtraFilters = useCallback(
    (next) =>
      applyReconciledFilters(compareExtraFilters, next, setCompareExtraFilters),
    [applyReconciledFilters, compareExtraFilters, setCompareExtraFilters],
  );
  const metricFilters = useMemo(() => {
    const mf = [];
    if (showErrors) mf.push(FILTER_FOR_ERRORS);
    if (showNonAnnotated) mf.push(FILTER_FOR_NON_ANNOTATED);
    return mf;
  }, [showErrors, showNonAnnotated]);

  // Derive groupBy from selectedTab for display
  const groupBy = selectedTab === "spans" ? "span" : "trace";

  const [selectedCallIds, setSelectedCallIds] = useState([]);
  const { observeId: routeObserveId } = useParams();
  // In user mode there is no project context — observeId is null and all
  // grids/queries omit project_id so the backend scopes by org.
  const observeId = isUserMode ? null : routeObserveId;
  // The view stays mounted when the project changes (header switch or
  // Back/Forward). Start each project with none of the previous one's
  // filters; its own stored filters are restored by the filtersStorageKey
  // effect after this render commits.
  const [filtersProjectId, setFiltersProjectId] = useState(observeId);
  if (filtersProjectId !== observeId) {
    setFiltersProjectId(observeId);
    setExtraFiltersRaw([]);
    setCompareExtraFiltersRaw([]);
    setFilterChipsSaved(false);
    setFilterTarget("primary");
    setSkillLink({
      source: null,
      sort: null,
      signature: null,
      dateKey: null,
      unreadable: false,
    });
  }
  const refreshSpanGridAfterAnnotation = useAnnotationGridRefresh(() =>
    refreshGridRef(
      selectedGraph === "compare" ? compareSpanGridRef : primarySpanGridRef,
    ),
  );
  const { mutate: addAnnotationValues } = useSpanAnnotationSave({
    projectId: observeId,
    onSaved: () => setOpenAnnotateDrawer(false),
    onWritten: refreshSpanGridAfterAnnotation,
  });
  // The environment test's hand-off, anchored on the bulk action.
  const [evidenceAnchor, setEvidenceAnchor] = useState(null);
  const { canEdit: canAddScenarios } = useSimulationAccess();
  // Any selection goes, select-all included: drafting runs 20 at a time.
  const evidenceAction = {
    id: EVIDENCE_ACTION_ID,
    label: EVIDENCE_COPY.action,
    icon: "solar:test-tube-linear",
    disabled: !observeId || !canAddScenarios,
    disabledReason: !observeId
      ? EVIDENCE_COPY.actionNoProject
      : !canAddScenarios
        ? HANDOFF_COPY.viewer
        : null,
  };
  const {
    primaryProjectId: primaryAgentGraphProjectId,
    compareProjectId: compareAgentGraphProjectId,
  } = useMemo(
    () =>
      resolveAgentGraphProjectScopes({
        routeProjectId: observeId,
        primaryFilters: extraFilters,
        compareFilters: compareExtraFilters,
      }),
    [compareExtraFilters, extraFilters, observeId],
  );
  const toolbarProjectId = useMemo(() => {
    if (observeId) return observeId;
    if (!isUserMode) return null;
    return singleProjectIdFromFilters(
      selectPanelGraphFilters(filterTarget, extraFilters, compareExtraFilters),
    );
  }, [compareExtraFilters, extraFilters, filterTarget, isUserMode, observeId]);

  // User mode: sessions routes back out to /dashboard/users/:id — users
  // self-nav is suppressed (we're already on the user). Project mode:
  // cross-nav into observe routes; group-by changes off a saved view
  // also clear the saved-view context so the new destination doesn't
  // inherit its filters.

  // Pulled up out of the larger useObserveHeader() destructure below so
  // handleGroupByChange (which clears activeViewConfig when navigating off
  // a saved view) can reference it without a TDZ. Same context call ID,
  // shape-stable from React.
  const { setActiveViewConfig: setActiveViewConfigFromCtx } =
    useObserveHeader();

  const switchSelectedTab = useCallback(
    (tab) => {
      setAutoSizeAllCols(false);
      setSelectedTab(tab);
      resetSpanGridStore();
      resetTraceGridStore();
    },
    [setSelectedTab],
  );

  const handleGroupByChange = useCallback(
    (groupKey) => {
      // Group-by changes off a saved view land on the corresponding default
      // tab — the saved view's filters/columns aren't meaningful for a
      // different group key, so we drop activeViewConfig and rewrite the
      // tab URL key. Detect saved view via readActiveViewTabId — any
      // `view-` tab counts here, including a bare `view-` with no id.
      const onSavedView = readActiveViewTabId(isUserMode) !== null;
      const bookmarkQuery = bookmarkedOnly ? "&bookmarked=true" : "";

      switch (groupKey) {
        case "none":
        case "trace":
          if (onSavedView) {
            setActiveViewConfigFromCtx(null);
            switchSelectedTab("trace");
            if (isUserMode) {
              navigate(`?userTab=traces&selectedTab=trace${bookmarkQuery}`, {
                replace: true,
              });
            } else {
              navigate(
                `/dashboard/observe/${observeId}/llm-tracing?tab=traces&selectedTab=trace${bookmarkQuery}`,
                { replace: true },
              );
            }
          } else {
            switchSelectedTab("trace");
          }
          break;
        case "span":
          if (onSavedView) {
            setActiveViewConfigFromCtx(null);
            switchSelectedTab("spans");
            if (isUserMode) {
              // User Detail has a single "Trace" fixed tab that hosts the
              // selectedTab toggle, so we land on userTab=traces with
              // selectedTab=spans.
              navigate(`?userTab=traces&selectedTab=spans${bookmarkQuery}`, {
                replace: true,
              });
            } else {
              navigate(
                `/dashboard/observe/${observeId}/llm-tracing?tab=traces&selectedTab=spans${bookmarkQuery}`,
                { replace: true },
              );
            }
          } else {
            switchSelectedTab("spans");
          }
          break;
        case "users":
          if (!isUserMode) {
            setActiveViewConfigFromCtx(null);
            navigate(`/dashboard/observe/${observeId}/users`);
          }
          break;
        case "sessions":
          if (isUserMode) {
            const params = carryUserDetailDateWindow(
              new URLSearchParams({ userTab: "sessions" }),
              new URLSearchParams(window.location.search),
            );
            navigate({
              pathname: `/dashboard/users/${encodeURIComponent(
                userIdForUserMode,
              )}`,
              search: `?${params}`,
            });
          } else {
            setActiveViewConfigFromCtx(null);
            navigate(`/dashboard/observe/${observeId}/sessions`);
          }
          break;
        default:
          break;
      }
    },
    [
      bookmarkedOnly,
      observeId,
      navigate,
      switchSelectedTab,
      setActiveViewConfigFromCtx,
      isUserMode,
      userIdForUserMode,
    ],
  );

  const hiddenGroupByOptions = useMemo(
    () => (isUserMode ? ["users"] : []),
    [isUserMode],
  );

  const [_loading, setLoading] = useState(false);
  const [_latestActive, setLatestActive] = useState(false);
  const graphBoxRef = useRef(null);
  const [_urlRowIndex, setUrlRowIndex, _removeUrlRowIndex] =
    useUrlState("rowIndex");

  const { resetStates, viewMode, setViewMode } = useLLMTracingStoreShallow(
    (state) => ({
      resetStates: state.resetStates,
      viewMode: state.viewMode,
      setViewMode: state.setViewMode,
    }),
  );
  const {
    selectedTraces,
    allTracesSelected,
    totalTraces,
    traceTotalLowerBound,
    traceTotalIsLowerBound,
  } = useTraceGridStoreShallow((s) => {
    return {
      selectedTraces: s.toggledNodes,
      allTracesSelected: s.selectAll,
      totalTraces: s.totalRowCount,
      traceTotalLowerBound: s.totalRowCountLowerBound,
      traceTotalIsLowerBound: s.totalRowCountIsLowerBound,
    };
  });

  const {
    selectedSpans,
    allSpansSelected,
    totalSpans,
    spanTotalLowerBound,
    spanTotalIsLowerBound,
  } = useSpanGridStoreShallow((s) => {
    return {
      selectedSpans: s.toggledNodes,
      allSpansSelected: s.selectAll,
      totalSpans: s.totalRowCount,
      spanTotalLowerBound: s.totalRowCountLowerBound,
      spanTotalIsLowerBound: s.totalRowCountIsLowerBound,
    };
  });

  // Filter-mode bulk endpoints (annotation queue & add-to-dataset) do not yet
  // accept a `bookmarked` scope flag. While `bookmarkedOnly` is active, disable
  // filter-mode select-all so bulk actions only target explicitly selected
  // bookmarked trace IDs and never leak non-bookmarked rows.
  const traceFilterSelectionAllowed = !bookmarkedOnly;
  const effectiveAllTracesSelected =
    allTracesSelected && traceFilterSelectionAllowed;
  const effectiveFilterSelectionMode =
    filterSelectionMode && traceFilterSelectionAllowed;

  const traceSelectionCount = getSelectionCountState({
    selectAll: effectiveAllTracesSelected,
    toggledNodes: selectedTraces,
    totalRowCount: totalTraces,
    totalRowCountLowerBound: traceTotalLowerBound,
    totalRowCountIsLowerBound: traceTotalIsLowerBound,
  });
  const spanSelectionCount = getSelectionCountState({
    selectAll: allSpansSelected,
    toggledNodes: selectedSpans,
    totalRowCount: totalSpans,
    totalRowCountLowerBound: spanTotalLowerBound,
    totalRowCountIsLowerBound: spanTotalIsLowerBound,
  });
  const spanSourceSelection = useMemo(() => {
    try {
      return {
        ids: spanSourceIdsFromPhysicalRowIds(selectedSpans || []),
        error: null,
      };
    } catch (error) {
      return { ids: [], error };
    }
  }, [selectedSpans]);
  // On the user page the trace grid's row ids carry each row's project.
  const selectedTraceIds = useMemo(
    () => traceIdsFromGridRowIds(selectedTraces),
    [selectedTraces],
  );
  const compareTraces = useMemo(
    () => parseCompareTraces(compareTracesParam, observeId),
    [compareTracesParam, observeId],
  );

  const {
    openReplaySessionDrawer,
    setIsReplayDrawerCollapsed,
    setCreatedReplay,
    setReplayType,
    setOpenReplaySessionDrawer,
  } = useReplaySessionsStoreShallow((s) => ({
    openReplaySessionDrawer: s.openReplaySessionDrawer,
    setIsReplayDrawerCollapsed: s.setIsReplayDrawerCollapsed,
    setCreatedReplay: s.setCreatedReplay,
    setReplayType: s.setReplayType,
    setOpenReplaySessionDrawer: s.setOpenReplaySessionDrawer,
  }));

  const { mutate: createReplaySessions, isPending: isCreatingReplaySessions } =
    useCreateReplaySessions();

  useEffect(() => {
    return () => {
      resetStates();
      resetSpanGridStore();
      resetTraceGridStore();
    };
  }, [resetStates]);

  // // Initialize graph height
  // useEffect(() => {
  //   const stateGraphHeight = useLLMTracingStore.getState().graphHeight;
  //   if (stateGraphHeight === null) {
  //     const rect = graphBoxRef.current.getBoundingClientRect();
  //     useLLMTracingStore.getState().setGraphHeight(rect.height);
  //   }
  // }, []);

  // const handleMouseDown = useCallback(() => {
  //   useLLMTracingStore.getState().setIsDraggingGraph(true);
  // }, []);

  // const handleMouseMove = useCallback((e) => {
  //   if (useLLMTracingStore.getState().isDraggingGraph) {
  //     const rect = graphBoxRef.current.getBoundingClientRect();
  //     let newHeight = e.clientY - rect.y;
  //     newHeight = Math.max(0, newHeight);
  //     newHeight = Math.round(newHeight);
  //     useLLMTracingStore.getState().setGraphHeight(newHeight);
  //   }
  // }, []);

  // const handleMouseUp = useCallback(() => {
  //   useLLMTracingStore.getState().setIsDraggingGraph(false);
  // }, []);

  // useEffect(() => {
  //   window.addEventListener("mousemove", handleMouseMove);
  //   window.addEventListener("mouseup", handleMouseUp);

  //   return () => {
  //     window.removeEventListener("mousemove", handleMouseMove);
  //     window.removeEventListener("mouseup", handleMouseUp);
  //   };
  // }, [handleMouseMove, handleMouseUp]);
  const [columns, setColumns] = useState(createInitialTracingColumns);

  const handleAddCustomColumns = useCallback(
    (newCols) => {
      setColumns((prev) => addCustomColumnsToTab(prev, selectedTab, newCols));
    },
    [selectedTab],
  );

  const handleRemoveCustomColumns = useCallback(
    (removeIds) => {
      const canonicalColumns =
        selectedTab === "spans"
          ? canonicalSpanColumnsRef.current
          : canonicalTraceColumnsRef.current;
      setColumns((prev) =>
        removeCustomColumnsFromTab(
          prev,
          selectedTab,
          removeIds,
          canonicalColumns,
        ),
      );
    },
    [selectedTab],
  );

  const [selectedPrimaryInterval, setSelectedPrimaryInterval] = useUrlState(
    "selectedInterval-0",
    "day",
  );
  const [selectedSecondaryInterval, setSelectedSecondaryInterval] = useUrlState(
    "selectedInterval-1",
    "day",
  );

  const { setTestDetailDrawerOpen } = useTestDetailSideDrawerStoreShallow(
    (state) => ({
      setTestDetailDrawerOpen: state.setTestDetailDrawerOpen,
    }),
  );
  const primaryTraceGridRef = useRef(null);
  const compareTraceGridRef = useRef(null);
  const primarySpanGridRef = useRef(null);
  const compareSpanGridRef = useRef(null);
  const primaryCallLogsGridRef = useRef(null);
  const compareCallLogsGridRef = useRef(null);
  const tracePage = getCurrentPageInfo(getLiveGridRefApi(primaryTraceGridRef));
  const spanPage = getCurrentPageInfo(getLiveGridRefApi(primarySpanGridRef));
  const isTracePageSelectAll =
    effectiveAllTracesSelected && !effectiveFilterSelectionMode;
  const isSpanPageSelectAll = allSpansSelected && !spanFilterSelectionMode;
  const tracePageSelectedRowIds = isTracePageSelectAll
    ? pageSelectedRowIds({
        pageRows: tracePage.pageRows,
        toggled: selectedTraces,
        selectAll: true,
      })
    : [];
  const spanPageSelectedRowIds = isSpanPageSelectAll
    ? pageSelectedRowIds({
        pageRows: spanPage.pageRows,
        toggled: selectedSpans,
        selectAll: true,
      })
    : [];
  const hasTracePageRows = tracePage.pageRows.length > 0;
  const hasSpanPageRows = spanPage.pageRows.length > 0;
  // Header select-all starts scoped to the current page so bulk actions (Add
  // tags, Delete, Move to dataset, Add to annotation queue) act on the visible
  // rows. Clicking SelectAllBanner opts into cross-page filter mode.
  const effectiveTraceSelectionCount =
    isTracePageSelectAll && hasTracePageRows
      ? { count: tracePageSelectedRowIds.length, isLowerBound: false }
      : traceSelectionCount;
  const effectiveSpanSelectionCount =
    isSpanPageSelectAll && hasSpanPageRows
      ? { count: spanPageSelectedRowIds.length, isLowerBound: false }
      : spanSelectionCount;
  const isTraceCrossPageSelectAll =
    effectiveFilterSelectionMode || (isTracePageSelectAll && !hasTracePageRows);
  const isSpanCrossPageSelectAll =
    spanFilterSelectionMode || (isSpanPageSelectAll && !hasSpanPageRows);
  const activeTraceRowIds = isTracePageSelectAll
    ? tracePageSelectedRowIds
    : selectedTraces;
  const activeSelectedTraceIds = isTracePageSelectAll
    ? traceIdsFromGridRowIds(tracePageSelectedRowIds)
    : selectedTraceIds;
  const activeSelectedTraceRefs = traceRefsFromGridRowIds(
    activeTraceRowIds,
    observeId,
  );
  const activeSpanSourceSelection = (() => {
    if (!isSpanPageSelectAll) return spanSourceSelection;
    try {
      return {
        ids: spanSourceIdsFromPhysicalRowIds(spanPageSelectedRowIds),
        error: null,
      };
    } catch (error) {
      return { ids: [], error };
    }
  })();
  const columnConfigureRef = useRef();
  // Drained by onGridReady on the primary grid.
  const pendingColumnStateRef = useRef(null);
  // Saved columnState baked into `columns` because applyColumnState is clobbered
  // when columnDefs rebuild from isVisible + array order.
  const pendingSavedColsRef = useRef(null);
  // Re-apply only fires on id-set change, so a manual drag/toggle isn't reverted.
  const appliedIdSetKeyRef = useRef(null);
  // Suppress the Save-view dirty signal while a saved view is still hydrating.
  const [isHydratingView, setIsHydratingView] = useState(false);
  // Canonical order per grid, to restore default when leaving a saved view.
  const canonicalTraceOrderRef = useRef(null);
  const canonicalSpanOrderRef = useRef(null);
  const canonicalTraceColumnsRef = useRef(
    TRACE_BUILT_IN_COLUMNS.map((column) => ({ ...column })),
  );
  const canonicalSpanColumnsRef = useRef(
    SPAN_BUILT_IN_COLUMNS.map((column) => ({ ...column })),
  );
  const simulatorConfigProjectRef = useRef(null);
  // Cols the user manually toggled; the saved-view re-stamp skips these.
  const userToggledColsRef = useRef(new Set());

  const {
    setHeaderConfig,
    activeViewConfig,
    setActiveViewConfig,
    registerGetViewConfig,
    registerGetViewRevision,
  } = useObserveHeader();
  const [displayTemplate, setDisplayTemplate] = useState(null);

  // keepPrevious: hold `source` across refetch so projectSource doesn't flicker
  // undefined mid-switch (would drop the voice saved-view custom columns).
  const {
    data: projectDetail,
    isPlaceholderData: projectDetailIsPlaceholder,
    isSuccess: projectDetailIsSuccess,
    isError: projectDetailIsError,
  } = useGetProjectDetails(observeId, !isUserMode, true, {
    includeHasVoiceCalls: true,
  });
  // User mode: behave like an OBSERVE project so the many projectSource
  // checks stay on the happy path.
  const projectSource = isUserMode
    ? PROJECT_SOURCE.OBSERVE
    : resolveEffectiveProjectSource(projectDetail);
  // The source this browser last read for the project. It only gates the
  // trace/span lists until project detail resolves (see projectSourceHint).
  const rememberedProjectSource = useMemo(
    () => (isUserMode ? null : readRememberedProjectSource(observeId)),
    [isUserMode, observeId],
  );
  useEffect(() => {
    if (isUserMode || projectDetailIsPlaceholder) return;
    rememberProjectSource(observeId, projectSource);
  }, [isUserMode, observeId, projectSource, projectDetailIsPlaceholder]);
  // A remembered simulator project will list voice calls: fetch that grid's
  // code alongside project detail instead of after it. Same loader as the
  // lazy CallLogsGrid, so it is the same chunk.
  useEffect(() => {
    if (rememberedProjectSource !== PROJECT_SOURCE.SIMULATOR) return;
    loadCallLogsGrid().catch(() => {});
  }, [rememberedProjectSource]);

  // The voice-call grids only show for simulator projects. Mount them once the
  // source resolves as simulator, then keep them mounted as before.
  const [voiceCallGridsMounted, setVoiceCallGridsMounted] = useState(
    projectSource === PROJECT_SOURCE.SIMULATOR,
  );
  if (projectSource === PROJECT_SOURCE.SIMULATOR && !voiceCallGridsMounted) {
    setVoiceCallGridsMounted(true);
  }

  useEffect(() => {
    if (projectSource !== PROJECT_SOURCE.SIMULATOR) return undefined;

    const refreshSimulatorRows = (event) => {
      if (event?.detail?.passive) return;
      const activeGridRef =
        selectedGraph === "compare"
          ? compareCallLogsGridRef
          : primaryCallLogsGridRef;
      activeGridRef.current?.autoRefresh?.();
    };

    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, refreshSimulatorRows);
    return () =>
      window.removeEventListener(
        OBSERVE_LIST_REFRESH_EVENT,
        refreshSimulatorRows,
      );
  }, [projectSource, selectedGraph]);

  // Keyed on simulator-or-not only: when project detail confirms a
  // non-simulator source, the restore effects must not re-run and give the
  // saved extra filters new ids, which would rebuild the early list request.
  const isSimulatorProject = projectSource === PROJECT_SOURCE.SIMULATOR;
  // A voice project's Trace tab lists its calls. Opened from a topic
  // (`topic=<lens>:<id>`), the call list is narrowed to the topic's calls,
  // and the server names the topic back for the bar above the list.
  const voiceTopic = isSimulatorProject
    ? topicParamOf(globalThis.location?.search)
    : null;
  // Another topic forgets the last one's count until its own page arrives.
  // Not on mount: the grid may already hold a page it has just reported.
  const listedVoiceTopic = useRef(voiceTopic);
  useEffect(() => {
    if (listedVoiceTopic.current === voiceTopic) return;
    listedVoiceTopic.current = voiceTopic;
    setTopicFilterMeta("traces", null);
  }, [voiceTopic]);
  const handleVoicePage = useCallback(
    (page) => setTopicFilterMeta("traces", callPageMetadata(page)),
    [],
  );
  const hydrateProjectFilterList = useCallback(
    (filters, createId) => {
      // SKILL items (SKILL-TRACES §6.3) are validated by skillFilters: the
      // shared hydrator would drop a grouped one, which changes the cohort.
      const { rows: hydrated } = hydrateFiltersWithSkills(filters, {
        createId,
        hydrateOthers: hydrateStoredFilterList,
        grain: "span",
      });
      return isSimulatorProject
        ? normalizeVoiceCallSavedFilters(hydrated)
        : hydrated;
    },
    [isSimulatorProject],
  );
  // Confirmed: this project's own detail (never the previous project's
  // placeholder) has a non-simulator source. Only then do the trace/span
  // grids show, and only then do they publish what they read: rows, columns,
  // totals and the Skills offer (see sourceConfirmationHold). Their requests
  // may start earlier from the remembered source; a project detail error, or
  // a response without a source, stops them.
  const { confirmedSource, requestSource } = resolveTraceListSources({
    isUserMode,
    projectDetail,
    isPlaceholderData: projectDetailIsPlaceholder,
    isSuccess: projectDetailIsSuccess,
    isError: projectDetailIsError,
    rememberedSource: rememberedProjectSource,
  });
  // The voice-call grids likewise run, show and write columns only on this
  // project's own detail, never on the previous project's placeholder.
  const voiceSourceConfirmed = confirmedSource === PROJECT_SOURCE.SIMULATOR;
  const traceListProjectReady = isTraceListProjectReady({
    projectId: observeId,
    projectSource: confirmedSource,
    allowOrgScope: isUserMode,
  });
  const traceListRequestReady = isTraceListProjectReady({
    projectId: observeId,
    projectSource: requestSource,
    allowOrgScope: isUserMode,
  });
  // An unconfirmed grid stays laid out but invisible (a grid inside
  // display: none requests no rows) and holds its responses until the source
  // is confirmed; a confirmed simulator source removes it.
  const traceListBoxSx = (selected) => ({
    display: selected && traceListRequestReady ? "block" : "none",
    visibility: traceListProjectReady ? "visible" : "hidden",
  });
  // The Voice screen lists voice calls (list_voice_calls), so its trace graph
  // must count the same population rather than every trace in the project.
  const traceGraphObserveType =
    projectSource === PROJECT_SOURCE.SIMULATOR && selectedTab !== "spans"
      ? "voice"
      : undefined;

  const effectiveViewMode = canonicalObserveViewMode({
    viewMode,
    isSimulator: projectSource === PROJECT_SOURCE.SIMULATOR,
    agentGraphEnabled: Boolean(primaryAgentGraphProjectId),
  });

  // Canonicalize the Zustand/URL state as well as the first rendered frame so
  // reloads and saved-view hydration cannot keep restoring removed modes.
  useEffect(() => {
    if (projectSource && effectiveViewMode !== viewMode) {
      setViewMode(effectiveViewMode);
    }
  }, [effectiveViewMode, projectSource, setViewMode, viewMode]);

  const defaultDateFilter = useMemo(
    () => getDefaultDateRangeForMode(isUserMode, "7D"),
    [isUserMode],
  );

  const [isPrimaryFilterOpen, setIsPrimaryFilterOpen] = useUrlState(
    `isFilterOpen-primary`,
    false,
  );
  const [externalFilterAnchor, setExternalFilterAnchor] = useState(null);

  const handleCompareFilterToggle = useCallback(
    (e, target = "primary") => {
      if (isPrimaryFilterOpen) {
        setIsPrimaryFilterOpen(false);
        setExternalFilterAnchor(null);
      } else {
        setFilterTarget(target);
        setExternalFilterAnchor(e?.currentTarget || null);
        setIsPrimaryFilterOpen(true);
      }
    },
    [isPrimaryFilterOpen, setIsPrimaryFilterOpen],
  );

  useEffect(() => {
    // Reset column state when observeId changes
    setAutoSizeAllCols(false);

    const gridRef =
      selectedTab === "trace" ? primaryTraceGridRef : primarySpanGridRef;

    withGridRefApi(gridRef, (api) => api.sizeColumnsToFit());
  }, [observeId]);

  const handleAutoSize = () => {
    const isSimulator = projectSource === PROJECT_SOURCE.SIMULATOR;

    const gridRef =
      isSimulator && selectedTab === "trace"
        ? selectedGraph === "primary"
          ? primaryCallLogsGridRef
          : compareCallLogsGridRef
        : selectedGraph === "primary"
          ? selectedTab === "trace"
            ? primaryTraceGridRef
            : primarySpanGridRef
          : selectedTab === "trace"
            ? compareTraceGridRef
            : compareSpanGridRef;

    const gridApi = gridRef.current?.api;
    if (!isGridApiLive(gridApi)) return;

    if (!gridApi.isAnimationFrameQueueEmpty?.()) return;

    const rowCount = gridApi.getDisplayedRowCount();
    if (rowCount === 0) return;

    const rowData = [];
    gridApi.forEachNode((node) => rowData.push(node.data));
    if (rowData.length === 0 || rowData.every((row) => !row)) return;

    if (!autoSizeAllCols) {
      setAutoSizeAllCols(true);
      const allDisplayedColumns = gridApi.getAllDisplayedColumns();

      const columnIdsToAutoSize = allDisplayedColumns.map((col) =>
        col.getColId(),
      );

      if (columnIdsToAutoSize.length > 0) {
        gridApi.autoSizeColumns(columnIdsToAutoSize, false);
      }
    } else {
      setAutoSizeAllCols(false);
      gridApi.sizeColumnsToFit();
    }
  };

  const defaultFilter = useMemo(() => getDefaultFilter(), []);

  const {
    filters: primaryTraceFilters,
    setFilters: setPrimaryTraceFilters,
    validatedFilters: primaryTraceValidatedFiltersRaw,
    setDateFilter: setPrimaryTraceDateFilter,
    dateFilter: primaryTraceDateFilter,
  } = useLLMTracingFilters(
    defaultFilter,
    defaultDateFilter,
    "primaryTraceFilter",
    "primaryTraceDateFilter",
    columns["primary-trace"],
    getFilterExtraProperties,
    skillLink.sort?.column_id === "latency",
  );

  const {
    filters: primarySpanFilters,
    setFilters: setPrimarySpanFilters,
    validatedFilters: primarySpanValidatedFiltersRaw,
    setDateFilter: setPrimarySpanDateFilter,
    dateFilter: primarySpanDateFilter,
  } = useLLMTracingFilters(
    defaultFilter,
    defaultDateFilter,
    "primarySpanFilter",
    "primarySpanDateFilter",
    columns["primary-spans"],
    getFilterExtraProperties,
  );

  const {
    filters: compareTraceFilters,
    setFilters: setCompareTraceFilters,
    validatedFilters: compareTraceValidatedFiltersRaw,
    setDateFilter: setCompareTraceDateFilter,
    dateFilter: compareTraceDateFilter,
  } = useLLMTracingFilters(
    defaultFilter,
    defaultDateFilter,
    "compareTraceFilter",
    "compareTraceDateFilter",
    columns["compare-trace"],
    getFilterExtraProperties,
  );

  const {
    filters: compareSpansFilters,
    setFilters: setCompareSpansFilters,
    validatedFilters: compareSpansValidatedFiltersRaw,
    setDateFilter: setCompareSpansDateFilter,
    dateFilter: compareSpansDateFilter,
  } = useLLMTracingFilters(
    defaultFilter,
    defaultDateFilter,
    "compareSpansFilter",
    "compareSpansDateFilter",
    columns["compare-spans"],
    getFilterExtraProperties,
  );

  // User mode injects a structural user_id filter into the primary filters
  // (not extraFilters, so it doesn't render as a removable chip).
  const userScopeFilter = useMemo(
    () =>
      isUserMode && userIdForUserMode
        ? [
            {
              column_id: "user_id",
              filter_config: {
                col_type: "SYSTEM_METRIC",
                filter_type: "text",
                filter_op: "equals",
                filter_value: userIdForUserMode,
              },
            },
          ]
        : [],
    [isUserMode, userIdForUserMode],
  );
  const primaryTraceValidatedFilters = useMemo(
    () => [...userScopeFilter, ...primaryTraceValidatedFiltersRaw],
    [userScopeFilter, primaryTraceValidatedFiltersRaw],
  );
  const filterBookmarkedSpans = Boolean(bookmarkedOnly) && !isSimulatorProject;
  const primarySpanValidatedFilters = useMemo(
    () => [
      ...userScopeFilter,
      ...primarySpanValidatedFiltersRaw,
      ...(filterBookmarkedSpans ? [BOOKMARKED_TRACE_FILTER] : []),
    ],
    [userScopeFilter, primarySpanValidatedFiltersRaw, filterBookmarkedSpans],
  );

  // Drop filter-mode opt-in when the selection becomes inconsistent (grid
  // cleared, tab switched, project changed, filter changed). User can
  // re-opt-in via the banner. Mirrored for spans below.
  useEffect(() => {
    if (!allTracesSelected) setFilterSelectionMode(false);
  }, [allTracesSelected]);
  useEffect(() => {
    if (!allSpansSelected) setSpanFilterSelectionMode(false);
  }, [allSpansSelected]);
  useEffect(() => {
    setFilterSelectionMode(false);
    setSpanFilterSelectionMode(false);
  }, [selectedTab, observeId]);
  useEffect(() => {
    setSpanFilterSelectionMode(false);
  }, [primarySpanValidatedFilters]);
  // Simulator: reset filter-mode when page-full-selection breaks.
  useEffect(() => {
    if (!simCallMeta.isAllOnPageSelected) {
      setSimCallFilterSelectionMode(false);
    }
  }, [simCallMeta.isAllOnPageSelected]);
  const tracePageSelectAllPageRef = useRef(null);
  const spanPageSelectAllPageRef = useRef(null);
  useEffect(() => {
    tracePageSelectAllPageRef.current = isTracePageSelectAll
      ? (getLiveGridRefApi(primaryTraceGridRef)?.paginationGetCurrentPage?.() ??
          0) + 1
      : null;
  }, [isTracePageSelectAll]);
  useEffect(() => {
    spanPageSelectAllPageRef.current = isSpanPageSelectAll
      ? (getLiveGridRefApi(primarySpanGridRef)?.paginationGetCurrentPage?.() ??
          0) + 1
      : null;
  }, [isSpanPageSelectAll]);
  useEffect(() => {
    const handlePageChanged = (event) => {
      const nextPage = event?.detail?.page;
      const pageSizeChanged = typeof event?.detail?.pageSize === "number";
      if (typeof nextPage !== "number" && !pageSizeChanged) return;
      // Header select-all starts page-scoped until the user opts into all
      // matching rows via SelectAllBanner. Changing pages or page size without
      // that opt-in clears the grid's inverted selectAll state so rows on the
      // next page are not automatically selected.
      if (
        selectedTab === "trace" &&
        isTracePageSelectAll &&
        (pageSizeChanged ||
          (tracePageSelectAllPageRef.current != null &&
            nextPage !== tracePageSelectAllPageRef.current))
      ) {
        deselectGridRef(primaryTraceGridRef);
      } else if (
        selectedTab === "spans" &&
        isSpanPageSelectAll &&
        (pageSizeChanged ||
          (spanPageSelectAllPageRef.current != null &&
            nextPage !== spanPageSelectAllPageRef.current))
      ) {
        deselectGridRef(primarySpanGridRef);
      }
    };
    window.addEventListener(OBSERVE_PAGE_CHANGED_EVENT, handlePageChanged);
    return () =>
      window.removeEventListener(OBSERVE_PAGE_CHANGED_EVENT, handlePageChanged);
  }, [selectedTab, isTracePageSelectAll, isSpanPageSelectAll]);
  const compareTraceValidatedFilters = useMemo(
    () => [...userScopeFilter, ...compareTraceValidatedFiltersRaw],
    [userScopeFilter, compareTraceValidatedFiltersRaw],
  );
  const compareSpansValidatedFilters = useMemo(
    () => [
      ...userScopeFilter,
      ...compareSpansValidatedFiltersRaw,
      ...(filterBookmarkedSpans ? [BOOKMARKED_TRACE_FILTER] : []),
    ],
    [userScopeFilter, compareSpansValidatedFiltersRaw, filterBookmarkedSpans],
  );

  // Every visualization must describe the same selected row set as its grid.
  // Keep Basic/Query filters, Display toggles, eval-only mode, and the active
  // date window in one normalized payload for Agent Graph and Agent Path.
  const primaryAgentGraphFilters = useMemo(
    () =>
      toBackendFilters(
        combineGraphFilters({
          filters:
            selectedTab === "trace"
              ? primaryTraceValidatedFilters
              : primarySpanValidatedFilters,
          extraFilters: [...userScopeFilter, ...extraFilters],
          metricFilters,
          dateFilter:
            selectedTab === "trace"
              ? primaryTraceDateFilter
              : primarySpanDateFilter,
          hasEvalFilter,
        }),
      ),
    [
      extraFilters,
      hasEvalFilter,
      metricFilters,
      primarySpanDateFilter,
      primarySpanValidatedFilters,
      primaryTraceDateFilter,
      primaryTraceValidatedFilters,
      selectedTab,
      userScopeFilter,
    ],
  );
  const compareAgentGraphFilters = useMemo(
    () =>
      toBackendFilters(
        combineGraphFilters({
          filters:
            selectedTab === "trace"
              ? compareTraceValidatedFilters
              : compareSpansValidatedFilters,
          extraFilters: [...userScopeFilter, ...compareExtraFilters],
          metricFilters,
          dateFilter:
            selectedTab === "trace"
              ? compareTraceDateFilter
              : compareSpansDateFilter,
          hasEvalFilter,
        }),
      ),
    [
      compareExtraFilters,
      compareSpansDateFilter,
      compareSpansValidatedFilters,
      compareTraceDateFilter,
      compareTraceValidatedFilters,
      hasEvalFilter,
      metricFilters,
      selectedTab,
      userScopeFilter,
    ],
  );

  // The Trace tab's list, opened from a topic, holds the topic's traces (a
  // voice project's, its calls): so do the chart and the graphs over it. The
  // Spans list takes no topic.
  const listTopic =
    !isUserMode && selectedTab === "trace"
      ? topicParamOf(globalThis.location?.search) ?? undefined
      : undefined;
  // The graphs filter at the grain of the grid their filters come from.
  const agentGraphObserveType = selectedTab === "trace" ? undefined : "span";

  // Agent Graph and Agent Path share one exact aggregate payload.
  // Cross-project user detail has no single topology identity. A Project
  // filter supplies that identity; until then the Display panel keeps this
  // mode disabled instead of rendering a misleading empty graph.
  const {
    data: agentGraphData,
    isLoading: isAgentGraphLoading,
    isError: isAgentGraphError,
    refusal: agentGraphRefusal,
    pollingPaused: isAgentGraphPollingPaused,
  } = useAgentGraph(primaryAgentGraphProjectId, primaryAgentGraphFilters, {
    enabled:
      Boolean(primaryAgentGraphProjectId) &&
      !(hasSkillFilter(primaryAgentGraphFilters) && !skillTracesEnabled) &&
      (effectiveViewMode === "agentGraph" || effectiveViewMode === "agentPath"),
    topic: listTopic,
    observeType: agentGraphObserveType,
  });

  // Agent Path keeps its existing compare request lifecycle. Agent Graph uses
  // CompareAgentGraph below so an unresolved compare scope mounts no request.
  const {
    data: compareAgentPathData,
    isLoading: isCompareAgentPathLoading,
    isError: isCompareAgentPathError,
    refusal: compareAgentPathRefusal,
    pollingPaused: isCompareAgentPathPollingPaused,
  } = useAgentGraph(compareAgentGraphProjectId, compareAgentGraphFilters, {
    enabled:
      Boolean(compareAgentGraphProjectId) &&
      !(hasSkillFilter(compareAgentGraphFilters) && !skillTracesEnabled) &&
      showCompare &&
      effectiveViewMode === "agentPath",
    topic: listTopic,
    observeType: agentGraphObserveType,
  });

  const [customAttributeSearch, setCustomAttributeSearch] = useState("");
  const preservedCustomAttributeKeys = useMemo(
    () =>
      Object.values(columns || {})
        .flat()
        .filter((column) => column?.groupBy === "Custom Columns")
        .map((column) => column.id)
        .filter(Boolean),
    [columns],
  );
  const { attributes, inventoryControlProps } = useCursorAttributeInventory({
    projectId: observeId,
    workspaceScope: isUserMode,
    workspaceScopeKey: currentWorkspaceId,
    discoveryMode: "eval_mapping",
    search: customAttributeSearch,
    preservedKeys: preservedCustomAttributeKeys,
    enabled:
      openCustomColumn &&
      Boolean(observeId || (isUserMode && currentWorkspaceId)),
  });

  const handleAgentNodeClick = useMemo(
    () => createAgentNodeClickHandler(setExtraFilters),
    [setExtraFilters],
  );

  const handleCompareAgentNodeClick = useMemo(
    () => createAgentNodeClickHandler(setCompareExtraFilters),
    [setCompareExtraFilters],
  );

  const handleSimulatorConfigLoaded = useCallback(
    (config) => {
      if (voiceSourceConfirmed && config?.length > 0) {
        // CallLogsGrid reports its pristine definitions before external saved-
        // view visibility/order is applied. Capture them even on a cold saved-
        // view entry so leaving the view restores hidden voice ids and order.
        const canonical = getCanonicalColumnSnapshot(config);
        canonicalTraceColumnsRef.current = canonical.columns;
        canonicalTraceOrderRef.current = canonical.order;
        const isFirstProjectConfig =
          simulatorConfigProjectRef.current !== observeId;
        simulatorConfigProjectRef.current = observeId;
        setColumns((prev) => {
          // Voice projects use CallLogsGrid (no per-fetch merge to drain
          // pending custom cols), so this callback is the only path that
          // drains them on backend column-count changes.
          const drainPending = (key, ref) => {
            const existing = prev[key] || [];
            const pending = ref?.current || [];
            if (pending.length > 0 && ref) {
              ref.current = [];
            }
            return mergeColumnsWithAuthoritativeConfig(
              existing,
              config,
              pending,
              { preserveCurrentOrder: !isFirstProjectConfig },
            );
          };
          const drained = {
            ...prev,
            "primary-trace": drainPending(
              "primary-trace",
              primaryTracePendingRef,
            ),
            "compare-trace": drainPending(
              "compare-trace",
              compareTracePendingRef,
            ),
          };
          // The drain resets to default order; re-apply the saved view's order
          // (the [columns] id-set guard skips this — same id-set).
          return pendingSavedColsRef.current
            ? applySavedColumns(
                drained,
                pendingSavedColsRef.current,
                userToggledColsRef.current,
              )
            : drained;
        });
      }
    },
    [observeId, voiceSourceConfirmed],
  );

  const queryClient = useQueryClient();

  const [selectedPrimaryGraphProperty, _setSelectedPrimaryGraphProperty] =
    useUrlState("selectedPrimaryGraphProperty", "");

  const setSelectedPrimaryGraphProperty = (property) => {
    trackEvent(Events.observeGraphPropertySelected, {
      [PropertyName.metric]: property,
      [PropertyName.graphType]: "primary",
    });

    _setSelectedPrimaryGraphProperty(property);
  };

  const [selectedPrimaryGraphEvals, setSelectedPrimaryGraphEvals] = useUrlState(
    "selectedPrimaryGraphEvals",
    [],
  );

  const [selectedCompareGraphProperty, _setSelectedCompareGraphProperty] =
    useUrlState("selectedCompareGraphProperty", "");

  const setSelectedCompareGraphProperty = (property) => {
    trackEvent(Events.observeGraphPropertySelected, {
      [PropertyName.metric]: property,
      [PropertyName.graphType]: "compare",
    });

    _setSelectedCompareGraphProperty(property);
  };

  const [selectedCompareGraphEvals, setSelectedCompareGraphEvals] = useUrlState(
    "selectedCompareGraphEvals",
    [],
  );

  const [selectedPrimaryGraphAttributes, setSelectedPrimaryGraphAttributes] =
    useUrlState("selectedPrimaryGraphAttributes", []);

  const [selectedCompareGraphAttributes, setSelectedCompareGraphAttributes] =
    useUrlState("selectedCompareGraphAttributes", []);

  const theme = useTheme();
  const isPhone = useMediaQuery(theme.breakpoints.down("sm"));

  // Combine drawer filters with graph filters for simulator projects
  const primaryCombinedFilters = useMemo(() => {
    const graphFilters = convertGraphSelectionsToFilters(
      selectedPrimaryGraphEvals,
      selectedPrimaryGraphAttributes,
      columns["primary-trace"],
    );
    return [...primaryTraceValidatedFilters, ...graphFilters];
  }, [
    primaryTraceValidatedFilters,
    selectedPrimaryGraphEvals,
    selectedPrimaryGraphAttributes,
    columns,
  ]);

  // Watch combined filters (validated + graph) — both POSTs send the
  // combined payload, so the validated subset alone would miss graph toggles.
  useEffect(() => {
    setFilterSelectionMode(false);
  }, [primaryCombinedFilters, bookmarkedOnly]);
  useEffect(() => {
    setSimCallFilterSelectionMode(false);
  }, [observeId, primaryCombinedFilters]);

  const compareCombinedFilters = useMemo(() => {
    const graphFilters = convertGraphSelectionsToFilters(
      selectedCompareGraphEvals,
      selectedCompareGraphAttributes,
      columns["compare-trace"],
    );
    return [...compareTraceValidatedFilters, ...graphFilters];
  }, [
    compareTraceValidatedFilters,
    selectedCompareGraphEvals,
    selectedCompareGraphAttributes,
    columns,
  ]);

  const setSpecificColumns = (key, columns) => {
    setColumns((prev) => ({ ...prev, [key]: columns }));
  };

  const resetFilters = useCallback(() => {
    setPrimaryTraceFilters(defaultFilter);
    setPrimarySpanFilters(defaultFilter);
    setCompareTraceFilters(defaultFilter);
    setCompareSpansFilters(defaultFilter);
  }, [
    defaultFilter,
    setPrimaryTraceFilters,
    setPrimarySpanFilters,
    setCompareTraceFilters,
    setCompareSpansFilters,
  ]);

  useEffect(() => {
    trackEvent(Events.pObserveFilterApplied, {
      [PropertyName.formFields]: {
        compareTraceValidatedFilters,
        primaryTraceValidatedFilters,
        primarySpanValidatedFilters,
        compareSpansValidatedFilters,
      },
    });
  }, [
    compareTraceValidatedFilters,
    primaryTraceValidatedFilters,
    primarySpanValidatedFilters,
    compareSpansValidatedFilters,
  ]);

  // User mode only — project mode already scopes to a single project.
  const projectFilterField = useProjectFilterField({ enabled: isUserMode });
  const hasAnnotatorFilter = useMemo(
    () =>
      [...(extraFilters || []), ...(compareExtraFilters || [])].some(
        (filter) => filter?.column_id === "annotator",
      ),
    [extraFilters, compareExtraFilters],
  );
  const { data: annotatorFilterOptions = [] } = useDashboardFilterValues({
    metricName: "annotator",
    metricType: "annotation_metric",
    projectIds: observeId ? [observeId] : [],
    // Keep this in sync with the TraceFilterPanel ValuePicker source so
    // applying a freshly-picked annotator can reuse the same cached options.
    source: "traces",
    pageSize: INTERACTIVE_TABLE_PAGE_SIZE,
    enabled: hasAnnotatorFilter,
  });
  const annotatorFilterLabelMap = useMemo(() => {
    const entries = annotatorFilterOptions
      .map((option) => {
        const value = String(getPickerOptionValue(option));
        if (!value) return null;
        const label = getPickerOptionLabel(option);
        const email = getPickerOptionSecondaryLabel(option);
        return [value, email ? `${label} (${email})` : label];
      })
      .filter(Boolean);
    return entries.length > 0 ? Object.fromEntries(entries) : null;
  }, [annotatorFilterOptions]);
  const toolbarFilterFields = useMemo(() => {
    const fields = projectFilterField ? [projectFilterField] : [];
    // The panel's property catalogue has no voice system metrics, so a chip
    // would have nothing to bind to and render an unselected row.
    if (projectSource === PROJECT_SOURCE.SIMULATOR) {
      const dependents = getSystemMetricFilterDefinition()[0]?.dependents || [];
      fields.push(
        ...dependents.map((d) => ({
          id: d.propertyId,
          name: d.propertyName,
          type: d.filterType?.type === "number" ? "number" : "string",
        })),
      );
    }
    return fields.length ? fields : undefined;
  }, [projectFilterField, projectSource]);
  // Map a filter's raw value back to the human label for chip display.
  const filterChipLabelMap = useMemo(() => {
    const map = {};
    if (projectFilterField?.choices?.length) {
      map.project_id = Object.fromEntries(
        projectFilterField.choices.map((c) => [c.value, c.label]),
      );
    }
    if (annotatorFilterLabelMap) {
      map.annotator = annotatorFilterLabelMap;
    }
    return Object.keys(map).length > 0 ? map : undefined;
  }, [projectFilterField, annotatorFilterLabelMap]);

  const [primaryFilterDefinition, setPrimaryFilterDefinition] = useState(() => {
    if (selectedTab === "trace") {
      return generateObserveTraceFilterDefinition(
        columns["primary-trace"],
        attributes,
        null,
        projectSource,
      );
    }
    return generateSpanObserveFilterDefinition(
      columns["primary-spans"],
      attributes,
    );
  });

  const [compareFilterDefinition, setCompareFilterDefinition] = useState(() => {
    if (selectedTab === "trace") {
      return generateObserveTraceFilterDefinition(
        columns["compare-trace"],
        attributes,
        null,
        projectSource,
      );
    }
    return generateSpanObserveFilterDefinition(
      columns["compare-trace"],
      attributes,
    );
  });

  // Memoized helper for preserving attribute definitions
  const preserveAttributeDefinitions = useMemo(() => {
    return (prevDefinition, newBaseDefinition) => {
      const attributionIndex = prevDefinition?.findIndex(
        (item) => item?.propertyName === "Attribute",
      );

      // Only preserve the old Attribute block if the user has active
      // attribute filters — otherwise always use the fresh definition
      // so that enriched type info (number/boolean) from the API is applied.
      const prevAttrBlock = prevDefinition?.[attributionIndex];
      const hasUserFilters =
        Array.isArray(prevAttrBlock?.selectedDependents) &&
        prevAttrBlock.selectedDependents.length > 0;

      if (hasUserFilters) {
        // Preserve user's active attribute filter selections
        const copy = [...newBaseDefinition];
        const copyAttributionIndex = copy?.findIndex(
          (item) => item?.propertyName === "Attribute",
        );
        if (copyAttributionIndex >= 0) {
          copy[copyAttributionIndex] = prevAttrBlock;
        }
        return copy;
      } else {
        // Generate fresh with enriched types from API
        return newBaseDefinition;
      }
    };
  }, []);

  useEffect(() => {
    if (selectedTab === "trace") {
      setPrimaryFilterDefinition((prevDefinition) => {
        const newBaseDefinition = generateObserveTraceFilterDefinition(
          columns["primary-trace"],
          attributes,
          primaryTraceFilters,
          projectSource,
        );
        return preserveAttributeDefinitions(prevDefinition, newBaseDefinition);
      });
    } else {
      setPrimaryFilterDefinition((prevDefinition) => {
        const newBaseDefinition = generateSpanObserveFilterDefinition(
          columns["primary-spans"],
          attributes,
          primarySpanFilters,
        );
        return preserveAttributeDefinitions(prevDefinition, newBaseDefinition);
      });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedTab, columns, attributes, preserveAttributeDefinitions]);

  useEffect(() => {
    if (selectedTab === "trace") {
      setCompareFilterDefinition((prevDefinition) => {
        const newBaseDefinition = generateObserveTraceFilterDefinition(
          columns["compare-trace"],
          attributes,
          compareTraceFilters,
          projectSource,
        );
        return preserveAttributeDefinitions(prevDefinition, newBaseDefinition);
      });
    } else {
      setCompareFilterDefinition((prevDefinition) => {
        const newBaseDefinition = generateSpanObserveFilterDefinition(
          columns["compare-spans"],
          attributes,
          compareSpansFilters,
        );
        return preserveAttributeDefinitions(prevDefinition, newBaseDefinition);
      });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedTab, columns, attributes, preserveAttributeDefinitions]);

  // const compareFilterDefinition = useMemo(() => {
  //   if (selectedTab === "trace") {
  //     return generateObserveTraceFilterDefinition(columns["compare-trace"]);
  //   }
  //   return generateSpanObserveFilterDefinition(columns["compare-spans"]);
  // }, [selectedTab, columns]);

  const refreshPrimary = useCallback(
    (setLoading = true, { includeAggregations = true } = {}) => {
      logger.debug("refreshPrimary", { setLoading });
      if (setLoading) {
        setLatestActive(true);
      }
      trackEvent(Events.pObserveRefreshClicked);
      if (projectSource === PROJECT_SOURCE.SIMULATOR) {
        primaryCallLogsGridRef.current?.refresh?.();
      } else {
        refreshGridRef(primaryTraceGridRef);
        refreshGridRef(primarySpanGridRef);
        if (includeAggregations) {
          queryClient.invalidateQueries({
            queryKey: ["llm-tracing-graph"],
          });
        }
      }
    },
    [queryClient, projectSource],
  );

  const refreshCompare = useCallback(
    (setLoading = true, { includeAggregations = true } = {}) => {
      logger.debug("refreshCompare", { setLoading });
      if (setLoading) {
        setLatestActive(true);
      }
      trackEvent(Events.pObserveRefreshClicked);
      if (projectSource === PROJECT_SOURCE.SIMULATOR) {
        compareCallLogsGridRef.current?.refresh?.();
      } else {
        refreshGridRef(compareTraceGridRef);
        refreshGridRef(compareSpanGridRef);
      }

      if (includeAggregations) {
        queryClient.invalidateQueries({
          queryKey: ["llm-tracing-graph"],
        });
      }
    },
    [projectSource, queryClient],
  );

  const refreshAll = useCallback(
    ({
      includeAggregations = true,
      listOnly = false,
      inPlace = false,
    } = {}) => {
      setLatestActive(true);
      // Call-log grids and the project-settings save re-read the loaded rows
      // in place. No event is sent here, so a header Reload sends its own.
      if (inPlace || projectSource === PROJECT_SOURCE.SIMULATOR) {
        refreshPrimary(false, { includeAggregations });
        refreshCompare(false, { includeAggregations });
        return false;
      }
      trackEvent(Events.pObserveRefreshClicked);
      // `manual` makes the grids reload a list-only refresh on any page.
      window.dispatchEvent(
        new CustomEvent(
          listOnly ? OBSERVE_LIST_REFRESH_EVENT : "observe-refresh",
          { detail: listOnly ? { observeId, manual: true } : { observeId } },
        ),
      );
      if (includeAggregations) {
        queryClient.invalidateQueries({
          queryKey: ["llm-tracing-graph"],
        });
      }
      return true;
    },
    [observeId, projectSource, queryClient, refreshCompare, refreshPrimary],
  );

  const columnKey = useMemo(() => {
    if (selectedGraph === "primary" && selectedTab === "trace") {
      return "primary-trace";
    }
    if (selectedGraph === "primary" && selectedTab === "spans") {
      return "primary-spans";
    }
    if (selectedGraph === "compare" && selectedTab === "trace") {
      return "compare-trace";
    }
    if (selectedGraph === "compare" && selectedTab === "spans") {
      return "compare-spans";
    }
    return "";
  }, [selectedGraph, selectedTab]);

  const onColumnVisibilityChange = (updatedData) => {
    // Record cols whose visibility the user just changed so the saved-view
    // re-stamp (the [columns] drain below) won't revert them.
    (columns[columnKey] || []).forEach((col) => {
      const next = updatedData[col.id];
      if (
        next !== undefined &&
        (col.isVisible !== false) !== (next !== false)
      ) {
        userToggledColsRef.current.add(col.id);
      }
    });
    setColumns((cols) => {
      const newCols =
        cols[columnKey]?.map((col) => ({
          ...col,
          isVisible: updatedData[col.id],
        })) || [];

      return {
        ...cols,
        [columnKey]: newCols,
      };
    });

    // updateProjectColumnVisibility(updatedData);
  };

  // The Topic column (Insights › Topics) on the Trace list. A voice
  // project's calls can't be narrowed to a topic, so it has none.
  const traceTopicColumn = useObserveTopicColumn({
    projectId: isSimulatorProject ? null : observeId,
    list: "traces",
  });
  const listsTopicColumn =
    traceTopicColumn.enabled && columnKey === "primary-trace";
  // View columns lists the Topic column too; its choice is the viewer's own.
  const handleColumnVisibility = (updatedData) => {
    const { topic, rest } = splitTopicVisibility(updatedData);
    if (topic !== undefined) {
      traceTopicColumn.setVisible(topic);
      const api = primaryTraceGridRef.current?.api;
      if (isGridApiLive(api)) api.setColumnsVisible([TOPIC_COLUMN_ID], topic);
    }
    onColumnVisibilityChange(rest);
  };
  const configureColumns = listsTopicColumn
    ? [
        ...(columns[columnKey] || []),
        topicColumnEntry(traceTopicColumn.visible),
      ]
    : columns[columnKey];

  // const { mutate: updateProjectColumnVisibility } = useMutation({
  //   mutationFn: (data) =>
  //     axios.post(endpoints.project.updateProjectColumnVisibility(), {
  //       projectId: observeId,
  //       visibility: data,
  //     }),
  // });

  const handleRowClicked = (params, page, pageLimit) => {
    const localIndex = params.rowIndex;
    const globalIndex = (page - 1) * pageLimit + localIndex;
    setUrlRowIndex({
      rowIndex: globalIndex,
      origin: "project",
      module: "project",
    });
    setTestDetailDrawerOpen({
      ...params?.data,
      ignoreCache: true,
    });
  };

  // Every filter of the Spans list as SpanGrid sends it: the date window,
  // filters, chips and the display toggles.
  const spanListFilters = useMemo(
    () =>
      toBackendFilters([
        ...primarySpanValidatedFilters,
        ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
        ...(extraFilters || []),
        ...(metricFilters || []),
      ]),
    [primarySpanValidatedFilters, hasEvalFilter, extraFilters, metricFilters],
  );

  const setLoadingEnhanced = useCallback(
    (v) => {
      setLoading(v);
      if (!v) {
        setLatestActive(v);
      }
    },
    [setLoading, setLatestActive],
  );

  // Date label for the toolbar — derive from current date interval URL param
  const dateLabel = useMemo(() => {
    const raw =
      selectedTab === "trace" ? primaryTraceDateFilter : primarySpanDateFilter;
    // dateFilter is { dateFilter: [start, end], dateOption: "6M" }
    const option = raw?.dateOption;
    if (option && option !== "Custom") {
      const labels = {
        Today: "Today",
        Yesterday: "Yesterday",
        "7D": "Past 7D",
        "30D": "Past 30D",
        "3M": "Past 3M",
        "6M": "Past 6M",
        "12M": "Past 12M",
      };
      return labels[option] || `Past ${option}`;
    }
    // Custom range — show dates
    return dateRangeText(raw?.dateFilter) || "Past 7D";
  }, [selectedTab, primaryTraceDateFilter, primarySpanDateFilter]);

  // wasOnSavedViewRef gates the null-branch reset to genuine saved-view →
  // default transitions so it doesn't clobber state that the mount hydrate
  // or apply branch is about to set.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const wasOnSavedViewRef = useRef(false);
  useEffect(() => {
    if (!activeViewConfig) {
      const wasOnSavedView = wasOnSavedViewRef.current;
      wasOnSavedViewRef.current = false;
      if (!wasOnSavedView) return;
      // Back to default tab — viewMode lives in Zustand (no URL key) so
      // reset explicitly; AG Grid columnState also needs an imperative reset.
      // The filters saved on the tab come back, as they do on a page load.
      let savedFilters = [];
      try {
        const rawFilters = filtersStorageKey
          ? localStorage.getItem(filtersStorageKey)
          : null;
        savedFilters = hydrateProjectFilterList(
          rawFilters ? JSON.parse(rawFilters)?.extra_filters : null,
          getRandomId,
        );
      } catch {
        /* ignore corrupted localStorage */
      }
      setExtraFiltersRaw((prev) =>
        prev.length === 0 && savedFilters.length === 0 ? prev : savedFilters,
      );
      setFilterChipsSaved(savedFilters.length > 0);
      setViewMode(DEFAULT_DISPLAY_CONFIG.viewMode);
      setDisplayTemplate(null);
      pendingColumnStateRef.current = null;
      pendingSavedColsRef.current = null;
      appliedIdSetKeyRef.current = null;
      setIsHydratingView(false);
      userToggledColsRef.current = new Set();
      primaryTracePendingRef.current = [];
      compareTracePendingRef.current = [];
      primarySpansPendingRef.current = [];
      compareSpansPendingRef.current = [];
      // Strip saved-view customs and reset isVisible on the remaining cols —
      // TraceGrid's merge preserves isVisible across fetches, so leaving a
      // view that hid columns would otherwise persist the hide state.
      setColumns((prev) => {
        const next = {};
        Object.keys(prev).forEach((ck) => {
          const stripped = (prev[ck] || []).filter(
            (c) => c.groupBy !== "Custom Columns",
          );
          const canonicalColumns = ck.includes("spans")
            ? canonicalSpanColumnsRef.current
            : canonicalTraceColumnsRef.current;
          const restored = restoreCanonicalColumnVisibility(
            mergeAuthoritativeNonCustomColumns(stripped, canonicalColumns),
            canonicalColumns,
          );
          // Restore default order (the saved view's order was baked into the slot).
          const canonical = ck.includes("spans")
            ? canonicalSpanOrderRef.current
            : canonicalTraceOrderRef.current;
          next[ck] = reorderColumns(restored, canonical);
        });
        return next;
      });
      // Re-hydrate from localStorage — the mount hydrate is keyed on
      // displayStorageKey and won't re-fire on a same-project tab toggle.
      try {
        const raw = displayStorageKey
          ? localStorage.getItem(displayStorageKey)
          : null;
        const saved = raw ? JSON.parse(raw) : null;
        if (saved?.customColumns) {
          // customColumns may be a legacy array or new {trace, spans}
          // object. Hydrate both primary and compare refs for the tab
          // type so a later compare-mode toggle works without another
          // localStorage read.
          const cloneEach = (arr) => arr.map((c) => ({ ...c }));
          if (Array.isArray(saved.customColumns)) {
            if (saved.customColumns.length > 0) {
              if (selectedTab === "trace") {
                primaryTracePendingRef.current = cloneEach(saved.customColumns);
                compareTracePendingRef.current = cloneEach(saved.customColumns);
              } else {
                primarySpansPendingRef.current = cloneEach(saved.customColumns);
                compareSpansPendingRef.current = cloneEach(saved.customColumns);
              }
            }
          } else {
            const traceCols = saved.customColumns.trace || [];
            const spansCols = saved.customColumns.spans || [];
            if (traceCols.length > 0) {
              primaryTracePendingRef.current = cloneEach(traceCols);
              compareTracePendingRef.current = cloneEach(traceCols);
            }
            if (spansCols.length > 0) {
              primarySpansPendingRef.current = cloneEach(spansCols);
              compareSpansPendingRef.current = cloneEach(spansCols);
            }
          }
        }
      } catch {
        /* ignore corrupted localStorage */
      }
      // Voice/simulator: handleSimulatorConfigLoaded only fires on column-
      // count changes, so saved-view → default transitions need an explicit
      // drain here.
      if (projectSource === PROJECT_SOURCE.SIMULATOR) {
        const primaryPending = primaryTracePendingRef.current || [];
        const comparePending = compareTracePendingRef.current || [];
        if (primaryPending.length > 0 || comparePending.length > 0) {
          setColumns((prev) => {
            return {
              ...prev,
              "primary-trace": mergeColumnsWithAuthoritativeConfig(
                prev["primary-trace"],
                canonicalTraceColumnsRef.current,
                primaryPending,
              ),
              "compare-trace": mergeColumnsWithAuthoritativeConfig(
                prev["compare-trace"],
                canonicalTraceColumnsRef.current,
                comparePending,
              ),
            };
          });
          primaryTracePendingRef.current = [];
          compareTracePendingRef.current = [];
        }
      } else {
        // The initialized fallback means all four slots are warm even if their
        // lazy grids never refetch after leaving a saved view. Merge stored
        // customs immediately instead of waiting forever in pending refs.
        const targets = [
          ["primary-trace", primaryTracePendingRef],
          ["compare-trace", compareTracePendingRef],
          ["primary-spans", primarySpansPendingRef],
          ["compare-spans", compareSpansPendingRef],
        ];
        setColumns((prev) => {
          let next = prev;
          targets.forEach(([slotKey, pendingRef]) => {
            const pending = pendingRef.current || [];
            if (pending.length === 0) return;
            const canonicalColumns = slotKey.includes("spans")
              ? canonicalSpanColumnsRef.current
              : canonicalTraceColumnsRef.current;
            const merged = mergeColumnsWithAuthoritativeConfig(
              prev[slotKey],
              canonicalColumns,
              pending,
            );
            if (merged !== prev[slotKey]) {
              if (next === prev) next = { ...prev };
              next[slotKey] = merged;
            }
            pendingRef.current = [];
          });
          return next;
        });
      }
      const activeApi =
        selectedTab === "trace"
          ? getLiveGridRefApi(primaryTraceGridRef)
          : getLiveGridRefApi(primarySpanGridRef);
      activeApi?.resetColumnState?.();
      return;
    }
    wasOnSavedViewRef.current = true;

    // Invalidate graph cache so switching views always triggers a fresh fetch.
    // Without this, a cached empty/error result from a previous queryKey can
    // persist when the view's extraFilters produce the same key as a failed request.
    queryClient.invalidateQueries({ queryKey: ["primary-graph"] });

    // Apply display settings
    setDisplayTemplate(
      normalizeDisplayTemplate(activeViewConfig.display_template),
    );
    const display = activeViewConfig.display || {};
    if (display.viewMode) setViewMode(display.viewMode);
    if (display.cellHeight) setCellHeight(display.cellHeight);
    if (display.showErrors !== undefined) setShowErrors(display.showErrors);
    if (display.showNonAnnotated !== undefined)
      setShowNonAnnotated(display.showNonAnnotated);
    if (display.showCompare !== undefined) setShowCompare(display.showCompare);
    if (display.hasEvalFilter !== undefined)
      setHasEvalFilter(display.hasEvalFilter);

    // Route hydration by the view's own tab type (selectedTab lags on a
    // cross-type switch and would mis-route customs into the wrong slot).
    const savedColIds = (display.columnState || []).map((c) => c?.colId);
    const viewTabType = savedColIds.includes("span_name")
      ? "spans"
      : savedColIds.includes("trace_name")
        ? "trace"
        : selectedTab;
    if (selectedTab !== viewTabType) setSelectedTab(viewTabType);

    // Strip customs from all slots + reset all pending refs so a prior view's
    // queued customs can't drain into this view's slot.
    setColumns((prev) =>
      clearSavedViewCustomColumns(
        prev,
        canonicalTraceColumnsRef.current,
        canonicalSpanColumnsRef.current,
      ),
    );
    primaryTracePendingRef.current = [];
    compareTracePendingRef.current = [];
    primarySpansPendingRef.current = [];
    compareSpansPendingRef.current = [];

    // Land this view's customs in its own tab's slots (primary + compare for a
    // later compare-mode toggle). Pending refs only drain on a datasource
    // fetch, and a warm slot may never refetch (params unchanged) — so merge
    // straight into non-empty slots and queue only for empty ones, whose
    // mount fetch drains reliably. Clone per slot so we don't mutate the cache.
    if (display.customColumns?.length > 0) {
      const targets =
        viewTabType === "trace"
          ? [
              ["primary-trace", primaryTracePendingRef],
              ["compare-trace", compareTracePendingRef],
            ]
          : [
              ["primary-spans", primarySpansPendingRef],
              ["compare-spans", compareSpansPendingRef],
            ];
      setColumns((prev) => {
        const next = { ...prev };
        const canonicalColumns =
          viewTabType === "trace"
            ? canonicalTraceColumnsRef.current
            : canonicalSpanColumnsRef.current;
        targets.forEach(([slot, pendingRef]) => {
          const fresh = display.customColumns.map((c) => ({ ...c }));
          const nonCustom = (prev[slot] || []).filter(
            (c) => c.groupBy !== "Custom Columns",
          );
          if (nonCustom.length > 0) {
            next[slot] = mergeColumnsWithAuthoritativeConfig(
              nonCustom,
              canonicalColumns,
              fresh,
            );
          } else {
            pendingRef.current = fresh;
          }
        });
        return next;
      });
    }

    // Bake visibility + order into `columns` (applyColumnState alone is clobbered
    // by the next columnDefs rebuild); the [columns] effect re-applies for cols
    // that merge in later.
    if (Array.isArray(display.columnState) && display.columnState.length > 0) {
      setIsHydratingView(true);
      userToggledColsRef.current = new Set();
      setColumns((prev) =>
        applySavedColumns(
          prev,
          display.columnState,
          userToggledColsRef.current,
        ),
      );
      pendingSavedColsRef.current = display.columnState;
      appliedIdSetKeyRef.current = null;

      const activeApi =
        viewTabType === "trace"
          ? getLiveGridRefApi(primaryTraceGridRef)
          : getLiveGridRefApi(primarySpanGridRef);
      if (activeApi?.applyColumnState) {
        activeApi.applyColumnState({
          state: display.columnState,
          applyOrder: true,
        });
      } else {
        pendingColumnStateRef.current = display.columnState;
      }
    }

    // dateFilter lives inside display because the backend serializer only
    // whitelists `display` for arbitrary sub-keys.
    if (display.dateFilter) {
      if (viewTabType === "trace") {
        setPrimaryTraceDateFilter(display.dateFilter);
      } else {
        setPrimarySpanDateFilter(display.dateFilter);
      }
    }

    // Hydrate persisted filters and upgrade the legacy pre-contract key names
    // before they hit the strict API serializer.
    const nextFilters = hydrateProjectFilterList(
      activeViewConfig.filters,
      getRandomId,
    );
    if (viewTabType === "trace") {
      setPrimaryTraceFilters(nextFilters);
    } else {
      setPrimarySpanFilters(nextFilters);
    }

    // Apply extraFilters unconditionally (independent of compare mode).
    setExtraFilters(
      hydrateProjectFilterList(activeViewConfig.extra_filters, getRandomId),
    );

    // Compare state — always replace, regardless of current showCompare state.
    const nextCompareFilters = hydrateProjectFilterList(
      activeViewConfig.compare_filters,
      getRandomId,
    );
    if (viewTabType === "trace") {
      setCompareTraceFilters(nextCompareFilters);
      if (activeViewConfig.compare_date_filter !== undefined) {
        setCompareTraceDateFilter(activeViewConfig.compare_date_filter);
      }
    } else {
      setCompareSpansFilters(nextCompareFilters);
      if (activeViewConfig.compare_date_filter !== undefined) {
        setCompareSpansDateFilter(activeViewConfig.compare_date_filter);
      }
    }
    setCompareExtraFilters(
      hydrateProjectFilterList(
        activeViewConfig.compare_extra_filters,
        getRandomId,
      ),
    );

    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeViewConfig, hydrateProjectFilterList]);

  // Drains pendingColumnStateRef once the lazy-loaded grid mounts.
  useEffect(() => {
    if (!pendingColumnStateRef.current) return;
    let attempts = 0;
    let timer = null;
    const tryApply = () => {
      const slotKey = slotKeyFromColumnState(
        pendingColumnStateRef.current,
        selectedTab === "trace" ? "primary-trace" : "primary-spans",
      );
      const api =
        slotKey === "primary-trace"
          ? getLiveGridRefApi(primaryTraceGridRef)
          : getLiveGridRefApi(primarySpanGridRef);
      if (
        api?.applyColumnState &&
        Array.isArray(pendingColumnStateRef.current)
      ) {
        api.applyColumnState({
          state: pendingColumnStateRef.current,
          applyOrder: true,
        });
        pendingColumnStateRef.current = null;
        return;
      }
      if (attempts++ < 20) {
        timer = setTimeout(tryApply, 100);
      }
    };
    tryApply();
    return () => {
      if (timer) clearTimeout(timer);
    };
  }, [activeViewConfig, selectedTab]);

  // Re-apply the saved view's visibility + order whenever cols merge in later
  // (the load effect can run before they land, and AG Grid drops their entries).
  useEffect(() => {
    if (pendingSavedColsRef.current) {
      // Re-apply only on id-set change, so a manual drag/toggle isn't reverted.
      // Slot from the view's own columnState (not selectedTab, which lags).
      const slotKey = slotKeyFromColumnState(
        pendingSavedColsRef.current,
        selectedTab === "trace" ? "primary-trace" : "primary-spans",
      );
      const idSetKey = (columns[slotKey] || [])
        .map((c) => c?.id)
        .sort()
        .join("|");
      if (idSetKey !== appliedIdSetKeyRef.current) {
        appliedIdSetKeyRef.current = idSetKey;
        // While hydrating, position late-merging columns per the saved order.
        // Once hydrated the user owns the order — only restamp visibility, so a
        // manual drag isn't reverted when the id-set changes (add/remove a
        // custom column). userToggledColsRef guards visibility; this guards order.
        const next = isHydratingView
          ? applySavedColumns(
              columns,
              pendingSavedColsRef.current,
              userToggledColsRef.current,
            )
          : restampColumns(
              columns,
              columnStateToHideMap(pendingSavedColsRef.current),
              userToggledColsRef.current,
            );
        if (next !== columns) setColumns(next);
      }
      // Hydration done once all the view's custom columns have merged in.
      const savedCustomIds = Array.isArray(
        activeViewConfig?.display?.customColumns,
      )
        ? activeViewConfig.display.customColumns.map((c) => c?.id)
        : [];
      const curCustomIds = new Set(
        (columns[slotKey] || [])
          .filter((c) => c?.groupBy === "Custom Columns")
          .map((c) => c?.id),
      );
      if (savedCustomIds.every((id) => curCustomIds.has(id))) {
        setIsHydratingView(false);
      }
    }
    if (!pendingColumnStateRef.current) return;
    const drainSlotKey = slotKeyFromColumnState(
      pendingColumnStateRef.current,
      selectedTab === "trace" ? "primary-trace" : "primary-spans",
    );
    const api =
      drainSlotKey === "primary-trace"
        ? getLiveGridRefApi(primaryTraceGridRef)
        : getLiveGridRefApi(primarySpanGridRef);
    if (!api?.applyColumnState) return;
    api.applyColumnState({
      state: pendingColumnStateRef.current,
      applyOrder: true,
    });
    pendingColumnStateRef.current = null;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [columns]);

  // Fallback: release the gate even if a saved custom col never loads, so the
  // Save-view button can't get stuck hidden (the merge check above clears sooner).
  // Armed only once the view's slot has columns and re-armed on every columns
  // change — on a cold load the first fetch can outlast the timer, and releasing
  // before columns exist skips the order-applying branch above for good.
  useEffect(() => {
    if (!isHydratingView) return undefined;
    const slotKey = slotKeyFromColumnState(
      pendingSavedColsRef.current,
      selectedTab === "trace" ? "primary-trace" : "primary-spans",
    );
    if ((columns[slotKey] || []).length === 0) return undefined;
    const t = setTimeout(() => setIsHydratingView(false), 2500);
    return () => clearTimeout(t);
  }, [isHydratingView, columns, selectedTab]);

  // ---------------------------------------------------------------------------
  // View persistence — auto-save display + reset/default
  // ---------------------------------------------------------------------------
  const { display: displayStorageKey, filters: filtersStorageKey } =
    savedViewStorageKeys(
      user?.id,
      currentWorkspaceId,
      observeId,
      isUserMode ? userIdForUserMode : null,
    );

  // The stored filters are those of the default tab. Clearing while a saved
  // view is open changes only what is shown there: null, nothing to delete.
  const clearableFiltersKey = useCallback(
    () => (readActiveViewTabId(isUserMode) ? null : filtersStorageKey),
    [isUserMode, filtersStorageKey],
  );
  const dropStoredFilters = useCallback(() => {
    const key = clearableFiltersKey();
    if (!key) return;
    try {
      localStorage.removeItem(key);
    } catch {
      /* noop */
    }
  }, [clearableFiltersKey]);

  // User-initiated clears (popover "Clear all" / chip-strip "Clear all").
  // Wipes the localStorage entry too — without this the saved filter
  // resurrects on the next project mount because the load effect for
  // `filtersStorageKey` restores any non-empty extraFilters it finds.
  const clearPrimaryExtraFilters = useCallback(() => {
    setExtraFilters([]);
    dropStoredFilters();
  }, [setExtraFilters, dropStoredFilters]);
  const handlePanelApplyExtraFilters = useCallback(
    (filters) => {
      startObserveFilterTimer("panel", filters?.length ?? 0);
      applyPanelExtraFilters(filters);
    },
    [applyPanelExtraFilters],
  );
  const handlePanelClearExtraFilters = useCallback(() => {
    startObserveFilterTimer("panel", 0);
    clearPrimaryExtraFilters();
  }, [clearPrimaryExtraFilters]);
  const handleChipRemoveFilter = useCallback(
    (idx) => {
      startObserveFilterTimer("chip_remove");
      const next = removeExtraFiltersAndSyncStorage(
        extraFilters,
        [idx],
        clearableFiltersKey(),
      );
      setExtraFilters(next);
    },
    [extraFilters, setExtraFilters, clearableFiltersKey],
  );
  const handleChipClearFilters = useCallback(() => {
    startObserveFilterTimer("chip_clear", 0);
    setExtraFilters([]);
  }, [setExtraFilters]);
  const clearCompareExtraFilters = useCallback(() => {
    setCompareExtraFilters([]);
    dropStoredFilters();
  }, [setCompareExtraFilters, dropStoredFilters]);

  // The toolbar search is one reserved "input_output" contains leaf in the
  // graph's own filters, so chips, Clear all, saved views and the stored
  // filters carry it like any other filter. In compare mode it edits the
  // graph whose pane is selected.
  const inputOutputSearchTarget =
    showCompare && selectedGraph === "compare" ? "compare" : "primary";
  const inputOutputSearch = inputOutputSearchValue(
    inputOutputSearchTarget === "compare" ? compareExtraFilters : extraFilters,
  );
  const handleInputOutputSearchChange = useCallback(
    (value) => {
      if (inputOutputSearchTarget === "compare") {
        applyReconciledFilters(
          compareExtraFilters,
          replaceInputOutputSearch(compareExtraFilters, value),
          setCompareExtraFilters,
        );
        return;
      }
      const next = replaceInputOutputSearch(extraFilters, value);
      startObserveFilterTimer("search", next.length);
      applyReconciledFilters(extraFilters, next, setExtraFilters);
    },
    [
      applyReconciledFilters,
      compareExtraFilters,
      extraFilters,
      inputOutputSearchTarget,
      setCompareExtraFilters,
      setExtraFilters,
    ],
  );

  // Pending custom cols, queued until the backend returns real columns so
  // the grid doesn't render with only-custom-col headers mid-load. One ref
  // per grid instance — a shared ref would race across the 4 mounted grids.
  const primaryTracePendingRef = useRef([]);
  const compareTracePendingRef = useRef([]);
  const primarySpansPendingRef = useRef([]);
  const compareSpansPendingRef = useRef([]);

  // Mount hydrate for the default tab. Saved-view tabs hydrate via the
  // apply effect above; seeding here on a saved-view URL would drain the
  // wrong customs before the view config arrives.
  useEffect(() => {
    if (activeViewTabId) return;
    try {
      const raw = displayStorageKey
        ? localStorage.getItem(displayStorageKey)
        : null;
      if (!raw) return;
      const saved = JSON.parse(raw);
      if (saved.viewMode) setViewMode(saved.viewMode);
      if (saved.cellHeight) setCellHeight(saved.cellHeight);
      if (saved.showErrors) setShowErrors(saved.showErrors);
      if (saved.showNonAnnotated) setShowNonAnnotated(saved.showNonAnnotated);
      if (saved.showCompare) setShowCompare(saved.showCompare);
      if (saved.hasEvalFilter) setHasEvalFilter(saved.hasEvalFilter);
      // Accept both new {trace, spans} object shape and legacy flat array
      // (treated as customs for the current tab only). Merge immediately when
      // a warm grid already has base columns; otherwise queue for that grid's
      // config callback. This closes the reload race where the callback fired
      // before this localStorage effect and the queued custom columns vanished.
      if (saved.customColumns) {
        const cloneEach = (arr) => arr.map((c) => ({ ...c }));
        let traceCols = [];
        let spansCols = [];
        if (Array.isArray(saved.customColumns)) {
          if (saved.customColumns.length > 0) {
            if (selectedTab === "trace") {
              traceCols = saved.customColumns;
            } else {
              spansCols = saved.customColumns;
            }
          }
        } else {
          traceCols = saved.customColumns.trace || [];
          spansCols = saved.customColumns.spans || [];
        }

        const targets = [
          ["primary-trace", primaryTracePendingRef, traceCols],
          ["compare-trace", compareTracePendingRef, traceCols],
          ["primary-spans", primarySpansPendingRef, spansCols],
          ["compare-spans", compareSpansPendingRef, spansCols],
        ];
        targets.forEach(([, pendingRef, persisted]) => {
          pendingRef.current = cloneEach(persisted);
        });
        setColumns((prev) => {
          let next = prev;
          targets.forEach(([slotKey, pendingRef, persisted]) => {
            if (persisted.length === 0) return;
            const slot = prev[slotKey] || [];
            const hasBaseColumns = slot.some(
              (col) => col?.groupBy !== "Custom Columns",
            );
            if (!hasBaseColumns) return;
            const canonicalColumns = slotKey.includes("spans")
              ? canonicalSpanColumnsRef.current
              : canonicalTraceColumnsRef.current;
            const merged = mergeColumnsWithAuthoritativeConfig(
              slot,
              canonicalColumns,
              persisted,
            );
            if (merged !== slot) {
              if (next === prev) next = { ...prev };
              next[slotKey] = merged;
            }
            pendingRef.current = [];
          });
          return next;
        });
      }
    } catch {
      /* ignore corrupted localStorage */
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [displayStorageKey]);

  // Finish seeding the chip filters from a deep link. extraFilters is what the
  // filter panel renders (ObserveToolbar treats it as its source of truth), so
  // a link that scopes the list through this channel is visible and editable
  // on arrival rather than silently applied. The rows themselves were applied
  // by the extraFilters initializer (readObserveLinkSeed, same hydration the
  // localStorage and saved-view paths use); this records what the link applied
  // for the source bar, and adapts the rows for the voice screen.
  useEffect(() => {
    if (!observeLinkSeed) return;
    const { rows: linkRows, rejected } = observeLinkSeed;
    if (rejected > 0) {
      // The list stays unfiltered; the notice shows until the person
      // filters or changes the dates themselves.
      setSkillLink((prev) => ({
        ...prev,
        unreadable: true,
        signature: filtersSignature([]),
        dateKey: JSON.stringify(primaryTraceDateFilter?.dateFilter ?? null),
      }));
      return;
    }
    if (linkRows.length === 0) return;
    const rows =
      projectSource === PROJECT_SOURCE.SIMULATOR
        ? normalizeVoiceCallSavedFilters(linkRows)
        : linkRows;
    if (hasSkillFilter(rows)) {
      setSkillLink((prev) => ({
        ...prev,
        signature: filtersSignature(toBackendFilters(rows)),
        dateKey: JSON.stringify(primaryTraceDateFilter?.dateFilter ?? null),
      }));
    }
    // Leave filterChipsSaved false so the chip strip renders: unlike the
    // localStorage restore below, a link's scope has never been saved, and the
    // strip is what makes it visible and dismissable on arrival. Set the seeded
    // array itself (not a re-hydrated copy with new ids): when it is still the
    // state this is a no-op, so the trace list keeps its first request; it only
    // changes state for the voice screen's rows, or to win over a mount-time
    // write that ran before this effect, as the link always has.
    setExtraFiltersRaw(rows);
    // Deliberately mount-only: later edits belong to the user, not the link.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Load saved filters from localStorage on mount (for default tab)
  useEffect(() => {
    if (activeViewTabId) return; // custom view tabs load from backend
    // Read from window.location for the same reason useUrlState's setter does:
    // it is updated synchronously by history.replaceState.
    const urlParams = new URLSearchParams(window.location.search);
    // A link carrying its own chip scope owns the whole restore: it was built
    // to show one thing, and this browser's last-used default would silently
    // widen it.
    if (urlParams.has(OBSERVE_LINK_FILTER_PARAM)) return;
    // The primary filter params are not intent — the trace list writes them
    // itself through useUrlState on every filter change, so they appear on any
    // page that has ever been filtered. All they tell us is that the URL
    // already holds the primary rows, which is a reason to skip those rows and
    // nothing else. Skipping the whole effect here would drop extra_filters and
    // the compare chips, which have no URL channel and no other source.
    const urlHoldsPrimary =
      urlParams.has("primaryTraceFilter") || urlParams.has("primarySpanFilter");
    try {
      const raw = filtersStorageKey
        ? localStorage.getItem(filtersStorageKey)
        : null;
      if (!raw) return;
      const saved = JSON.parse(raw);
      if (!urlHoldsPrimary && saved.filters?.length > 0) {
        const filtersWithIds = hydrateProjectFilterList(
          saved.filters,
          getRandomId,
        );
        if (saved.tabType === "spans") {
          setPrimarySpanFilters(filtersWithIds);
        } else {
          setPrimaryTraceFilters(filtersWithIds);
        }
      }
      if (saved.extra_filters?.length > 0) {
        const extraFiltersWithIds = hydrateProjectFilterList(
          saved.extra_filters,
          getRandomId,
        );
        if (extraFiltersWithIds.length > 0) {
          setExtraFiltersRaw(extraFiltersWithIds);
          setFilterChipsSaved(true);
        }
      }
      if (saved.showCompare) {
        if (saved.compare_filters?.length > 0) {
          const compareFiltersWithIds = hydrateProjectFilterList(
            saved.compare_filters,
            getRandomId,
          );
          if (saved.tabType === "spans") {
            setCompareSpansFilters(compareFiltersWithIds);
          } else {
            setCompareTraceFilters(compareFiltersWithIds);
          }
        }
        if (saved.compare_date_filter) {
          if (saved.tabType === "spans") {
            setCompareSpansDateFilter(saved.compare_date_filter);
          } else {
            setCompareTraceDateFilter(saved.compare_date_filter);
          }
        }
        if (saved.compare_extra_filters?.length > 0) {
          setCompareExtraFiltersRaw(
            hydrateProjectFilterList(saved.compare_extra_filters, getRandomId),
          );
        }
      }
    } catch {
      /* ignore corrupted localStorage */
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filtersStorageKey, hydrateProjectFilterList]);

  // Helper: get current custom columns
  const getCustomColumns = useCallback(() => {
    const customByTab = selectCustomColumnsByTab(columns);
    return selectedTab === "spans" ? customByTab.spans : customByTab.trace;
  }, [columns, selectedTab]);

  // Used by the localStorage save so adding customs on one tab doesn't
  // wipe the other's customs (storage key is project-scoped, not tab-scoped).
  const getCustomColumnsByTab = useCallback(() => {
    return selectCustomColumnsByTab(columns);
  }, [columns]);

  const { mutate: updateSavedView, isPending: isUpdatingSavedView } =
    useUpdateSavedView(observeId);
  // Shares the tab bar's query cache (same key) — no extra fetch.
  const { data: savedViewsData } = useGetSavedViews(observeId);
  const { data: workspaceSavedViews } = useGetWorkspaceSavedViews(
    isUserMode ? USER_DETAIL_TAB_TYPE : null,
  );
  const refreshSavedViews = useRefreshSavedViews(
    observeId,
    isUserMode ? USER_DETAIL_TAB_TYPE : undefined,
  );
  const [viewConflict, setViewConflict] = useState(null);
  const [saveTransportError, setSaveTransportError] = useState(false);
  const loadedViewRef = useRef(null);
  // Workspace-scoped update for user_detail mode — only invoked when isUserMode.
  const {
    mutate: updateWorkspaceSavedView,
    isPending: isUpdatingWorkspaceView,
  } = useUpdateWorkspaceSavedView(USER_DETAIL_TAB_TYPE);

  // activeViewConfig and observeId re-read the URL after a view or project
  // switch, so keep both even though the body reads window.location directly.
  const activeViewTabId = useMemo(
    () => readActiveViewTabId(isUserMode),
    [activeViewConfig, isUserMode, observeId],
  );

  const activeSavedView = (
    isUserMode ? workspaceSavedViews : savedViewsData
  )?.custom_views?.find((v) => v.id === activeViewTabId);
  // Keep the revision the editor actually loaded, even if a background list
  // refresh sees a newer version while this draft is dirty.
  useEffect(() => {
    if (!activeViewTabId) loadedViewRef.current = null;
    else if (activeSavedView && loadedViewRef.current?.id !== activeViewTabId)
      loadedViewRef.current = activeSavedView;
  }, [activeViewTabId, activeSavedView]);
  const handleSaveAsNewView = useCallback(
    () => useTabStore.getState().requestSaveAsNew(),
    [],
  );

  const buildViewConfig = useCallback(() => {
    // columnState lives inside `display` because the backend serializer
    // whitelists `display` for arbitrary subkeys.
    const activeGridApi =
      selectedTab === "trace"
        ? getLiveGridRefApi(primaryTraceGridRef)
        : getLiveGridRefApi(primarySpanGridRef);
    // Voice (CallLogsGrid) has no grid api here — derive columnState from the store.
    let rawColumnState =
      projectSource === PROJECT_SOURCE.SIMULATOR
        ? (columns[columnKey] || []).map((c) => ({
            colId: c.id,
            hide: c.isVisible === false,
          }))
        : activeGridApi?.getColumnState?.() ?? undefined;
    if (
      isPhone &&
      selectedTab === "trace" &&
      projectSource !== PROJECT_SOURCE.SIMULATOR &&
      rawColumnState
    ) {
      // The API describes the primary grid, even with the comparison pane
      // selected. Keep its ordering and other state, not its phone-only hide.
      const hidden = new Set(
        columns["primary-trace"]
          .filter((c) => c.isVisible === false)
          .map((c) => c.id),
      );
      rawColumnState = rawColumnState.map((c) => ({
        ...c,
        hide: hidden.has(c.colId),
      }));
    }
    // Dedup colIds before persisting — the store-derived save path avoids
    // AG Grid's own colId uniqueness.
    const seenColIds = new Set();
    const columnState = Array.isArray(rawColumnState)
      ? rawColumnState.filter((c) => {
          if (c?.colId == null) return true;
          if (seenColIds.has(c.colId)) return false;
          seenColIds.add(c.colId);
          return true;
        })
      : rawColumnState;
    const currentDisplay = {
      ...activeViewConfig?.display,
      viewMode,
      cellHeight,
      showErrors,
      showNonAnnotated,
      showCompare,
      hasEvalFilter,
      customColumns: getCustomColumns(),
      // dateFilter lives inside display for backend-whitelist compatibility.
      dateFilter:
        selectedTab === "trace"
          ? primaryTraceDateFilter
          : primarySpanDateFilter,
      ...(columnState ? { columnState } : {}),
    };
    // The API accepts display templates on saved trace views only; other
    // views drop any stale template on their next save.
    const savedViewTabType = activeSavedView?.tab_type;
    const persistsDisplayTemplate = savedViewTabType
      ? savedViewTabType === "traces"
      : selectedTab === "trace";
    const { display_template: _storedTemplate, ...configWithoutTemplate } =
      activeViewConfig ?? {};
    const config = {
      ...(persistsDisplayTemplate ? activeViewConfig : configWithoutTemplate),
      display: currentDisplay,
      filters: serializeTraceFiltersForPersistence(
        selectedTab === "trace" ? primaryTraceFilters : primarySpanFilters,
      ),
      extra_filters: serializeTraceFiltersForPersistence(extraFilters),
      ...(persistsDisplayTemplate && displayTemplate
        ? { display_template: displayTemplate }
        : {}),
    };
    if (showCompare) {
      config.compare_filters = serializeTraceFiltersForPersistence(
        selectedTab === "trace" ? compareTraceFilters : compareSpansFilters,
      );
      config.compare_date_filter =
        selectedTab === "trace"
          ? compareTraceDateFilter
          : compareSpansDateFilter;
      config.compare_extra_filters =
        serializeTraceFiltersForPersistence(compareExtraFilters);
    }
    if (!showCompare) {
      delete config.compare_filters;
      delete config.compare_date_filter;
      delete config.compare_extra_filters;
    }
    return config;
  }, [
    activeViewConfig,
    viewMode,
    cellHeight,
    showErrors,
    showNonAnnotated,
    showCompare,
    hasEvalFilter,
    getCustomColumns,
    selectedTab,
    primaryTraceFilters,
    primarySpanFilters,
    primaryTraceDateFilter,
    primarySpanDateFilter,
    compareTraceFilters,
    compareSpansFilters,
    compareTraceDateFilter,
    compareSpansDateFilter,
    extraFilters,
    compareExtraFilters,
    projectSource,
    isPhone,
    columns,
    columnKey,
    displayTemplate,
    activeSavedView?.tab_type,
  ]);

  useEffect(() => {
    registerGetViewConfig(buildViewConfig);
    return () => registerGetViewConfig(null);
  }, [registerGetViewConfig, buildViewConfig]);

  useEffect(() => {
    registerGetViewRevision?.(() => loadedViewRef.current?.revision ?? null);
    return () => registerGetViewRevision?.(null);
  }, [registerGetViewRevision]);

  // The save precondition belongs to the editor baseline, not a newer list response.
  const handleSaveView = useCallback(() => {
    if (!activeViewTabId || isUpdatingSavedView || isUpdatingWorkspaceView)
      return;
    if (activeSavedView && !activeSavedView.can_edit) {
      handleSaveAsNewView();
      return;
    }
    const config = buildViewConfig();
    const mutate = isUserMode ? updateWorkspaceSavedView : updateSavedView;
    setSaveTransportError(false);
    mutate(
      {
        id: activeViewTabId,
        config,
        expected_revision: loadedViewRef.current?.revision,
      },
      {
        onSuccess: (response) => {
          loadedViewRef.current = response?.data?.result;
          setActiveViewConfig(response?.data?.result?.config ?? config);
          useTabStore.getState().clearDirty();
          enqueueSnackbar("Saved", { variant: "success" });
        },
        onError: (err) => {
          const { kind, current } = classifySavedViewError(err);
          if (kind === "conflict") setViewConflict(current);
          else if (kind === "unavailable_record") {
            removeSavedViewFromCache(queryClient, activeViewTabId);
            loadedViewRef.current = null;
            setActiveViewConfig(null);
            useTabStore.getState().clearDirty();
            enqueueSnackbar("This view is unavailable", { variant: "error" });
            if (isUserMode) {
              const url = new URL(window.location.href);
              url.searchParams.delete("userTab");
              navigate(`${url.pathname}${url.search}`, { replace: true });
            } else
              navigate(
                `/dashboard/observe/${observeId}/llm-tracing?tab=traces&selectedTab=trace`,
                { replace: true },
              );
          } else if (kind === "unavailable_transport")
            setSaveTransportError(true);
          else
            enqueueSnackbar(
              kind === "precondition"
                ? "Refresh the page and try again."
                : getRequestErrorMessage(err, "Failed to update view"),
              { variant: "error" },
            );
        },
      },
    );
  }, [
    activeViewTabId,
    activeSavedView,
    buildViewConfig,
    isUserMode,
    updateSavedView,
    updateWorkspaceSavedView,
    setActiveViewConfig,
    handleSaveAsNewView,
    isUpdatingSavedView,
    isUpdatingWorkspaceView,
    navigate,
    observeId,
    queryClient,
  ]);

  // A saved view is stored on the server, which refuses a Viewer; the default
  // tab keeps its filters in this browser, so everyone may save there.
  const canStartRuns = useCanStartRuns();
  const isObserveViewer = useIsObserveViewer();
  const canWrite = canStartRuns && !isObserveViewer;
  const canSaveFilters = canWrite || !activeViewTabId;

  // Filter-bar Save on a saved view. Moving the baseline on success keeps
  // Save view from staying visible for changes that were just saved.
  const saveFiltersToActiveView = useCallback(() => {
    const config = buildViewConfig();
    updateSavedView(
      { id: activeViewTabId, config },
      {
        onSuccess: (response) => {
          setFilterChipsSaved(true);
          setActiveViewConfig(response?.data?.result?.config ?? config);
          enqueueSnackbar("Filters saved", { variant: "success" });
        },
        onError: (err) => {
          enqueueSnackbar(
            getRequestErrorMessage(err, "Failed to save filters"),
            { variant: "error" },
          );
        },
      },
    );
  }, [activeViewTabId, buildViewConfig, updateSavedView, setActiveViewConfig]);

  // Default tab only — saved views go through handleSaveView instead.
  useEffect(() => {
    if (activeViewTabId) return;
    const currentDisplay = {
      viewMode,
      cellHeight,
      showErrors,
      showNonAnnotated,
      showCompare,
      hasEvalFilter,
      // Keyed by tab type so adding a custom on spans doesn't overwrite
      // traces' customs (storage key is project-scoped, not tab-scoped).
      customColumns: getCustomColumnsByTab(),
    };
    try {
      if (displayStorageKey)
        localStorage.setItem(displayStorageKey, JSON.stringify(currentDisplay));
    } catch {
      /* quota exceeded */
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    viewMode,
    cellHeight,
    showErrors,
    showNonAnnotated,
    showCompare,
    hasEvalFilter,
    displayStorageKey,
    getCustomColumnsByTab,
  ]);

  const handleAddEvals = useCallback(() => {
    const isTrace = selectedTab === "trace";
    const returnTo =
      typeof window !== "undefined"
        ? `${window.location.pathname}${window.location.search}`
        : undefined;
    // User mode carries the grid's user scope, and the project when the pane
    // is narrowed to one.
    const url = buildAddEvalsDraft({
      observeId: primaryAgentGraphProjectId,
      rowType: isTrace ? "traces" : "spans",
      mainFilters: [
        ...userScopeFilter,
        ...(isTrace ? primaryTraceFilters : primarySpanFilters),
      ],
      extraFilters,
      dateFilter: isTrace ? primaryTraceDateFilter : primarySpanDateFilter,
      returnTo,
    });
    navigate(url);
  }, [
    selectedTab,
    primaryAgentGraphProjectId,
    userScopeFilter,
    primaryTraceFilters,
    primarySpanFilters,
    primaryTraceDateFilter,
    primarySpanDateFilter,
    extraFilters,
    navigate,
  ]);

  // Instant eval and Insights ask about exactly the traces the grid shows: its
  // date window, filters, chips and toggles, as its list request sends them,
  // and open with the tab's date preset. "Show simulated calls" isn't carried:
  // it exists only on simulator projects, where neither is offered.
  const traceViewSeed = useMemo(
    () =>
      viewSeed({
        unit: "traces",
        filters: toBackendFilters([
          ...primaryCombinedFilters,
          ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
          ...(extraFilters || []),
          ...(metricFilters || []),
        ]),
        dateFilter: primaryTraceDateFilter,
      }),
    [
      primaryCombinedFilters,
      hasEvalFilter,
      extraFilters,
      metricFilters,
      primaryTraceDateFilter,
    ],
  );
  // The Spans tab asks about exactly the spans its grid shows (SpanGrid sends
  // the same list, its date window included).
  const spanViewSeed = useMemo(
    () =>
      viewSeed({
        unit: "spans",
        filters: spanListFilters,
        dateFilter: primarySpanDateFilter,
      }),
    [spanListFilters, primarySpanDateFilter],
  );
  // Evaluate → Ask a question: the Ask page, about the rows this tab shows,
  // with the Trace list's topic filter when one is on.
  const openAsk = useCallback(() => {
    const topicFilter =
      selectedTab === "spans" || isUserMode || isSimulatorProject
        ? null
        : readTopicFilter(globalThis.location?.search);
    const named = useTopicFilterMeta.getState().traces?.name;
    navigate(
      askLink(
        observeId,
        selectedTab === "spans"
          ? spanViewSeed
          : withTopicOfList(traceViewSeed, topicFilter, named),
      ),
    );
  }, [
    selectedTab,
    spanViewSeed,
    traceViewSeed,
    observeId,
    navigate,
    isUserMode,
    isSimulatorProject,
  ]);
  const openInsights = useCallback(() => {
    navigate(insightsReportLink(observeId, traceViewSeed));
  }, [observeId, traceViewSeed, navigate]);
  const openScoreAnalytics = useCallback(() => {
    if (!observeId) return;
    navigate(
      `/dashboard/observe/${observeId}/score-analytics?tab=score-analytics`,
    );
  }, [observeId, navigate]);
  const bulkExportAttributeKeys = useMemo(
    () =>
      selectedTab === "trace"
        ? getRequestedTraceAttributeKeys(columns["primary-trace"])
        : [],
    [selectedTab, columns],
  );
  const locationSearch = globalThis.location?.search || "";
  const bulkExportConfig = useMemo(() => {
    if (!observeId || projectSource === PROJECT_SOURCE.SIMULATOR) {
      return undefined;
    }
    const isSpans = selectedTab === "spans";
    const topicParam =
      isSpans || isUserMode
        ? ""
        : readTopicFilter(locationSearch)?.param || "";
    return {
      projectId: observeId,
      rowType: isSpans ? "spans" : "traces",
      filters: isSpans ? spanViewSeed.filters : traceViewSeed.filters,
      attributeKeys: bulkExportAttributeKeys,
      bookmarkedOnly: !isSpans && Boolean(bookmarkedOnly),
      ...(topicParam ? { topic: topicParam } : {}),
    };
  }, [
    observeId,
    projectSource,
    selectedTab,
    isUserMode,
    locationSearch,
    spanViewSeed.filters,
    traceViewSeed.filters,
    bulkExportAttributeKeys,
    bookmarkedOnly,
  ]);

  useEffect(() => {
    // In user mode the page lives outside the observe shell — its parent
    // (CrossProjectUserDetailPage) renders its own header.
    if (isUserMode) return;
    setHeaderConfig({
      text: "LLM Tracing",
      filterTrace: traceViewSeed.filters,
      filterSpan: spanViewSeed.filters,
      selectedTab: selectedTab,
      refreshData: refreshAll,
      resetFilters: resetFilters,
    });
  }, [
    isUserMode,
    selectedTab,
    refreshAll,
    setHeaderConfig,
    traceViewSeed.filters,
    spanViewSeed.filters,
    resetFilters,
  ]);

  const handleResetView = useCallback(() => {
    if (activeViewConfig) {
      setActiveViewConfig({ ...activeViewConfig });
      useTabStore.getState().clearDirty();
      return;
    }
    setViewMode(DEFAULT_DISPLAY_CONFIG.viewMode);
    setHasEvalFilter(DEFAULT_DISPLAY_CONFIG.hasEvalFilter);
    setShowCompare(DEFAULT_DISPLAY_CONFIG.showCompare);
    setCellHeight(DEFAULT_DISPLAY_CONFIG.cellHeight);
    setShowErrors(DEFAULT_DISPLAY_CONFIG.showErrors);
    setShowNonAnnotated(DEFAULT_DISPLAY_CONFIG.showNonAnnotated);
    setBookmarkedOnly(false);
    // A saved view's late-column restamp runs whenever the id set changes.
    // Clear that hydration state before Reset removes customs, otherwise the
    // saved hide map immediately overwrites the canonical visibility again.
    clearSavedColumnHydrationRefs({
      pendingColumnStateRef,
      pendingSavedColsRef,
      appliedIdSetKeyRef,
      userToggledColsRef,
    });
    setIsHydratingView(false);
    if (selectedTab === "spans") {
      primarySpansPendingRef.current = [];
      compareSpansPendingRef.current = [];
    } else {
      primaryTracePendingRef.current = [];
      compareTracePendingRef.current = [];
    }
    // Primary/compare share one persisted custom-column selection per tab.
    const canonicalColumns =
      selectedTab === "spans"
        ? canonicalSpanColumnsRef.current
        : canonicalTraceColumnsRef.current;
    setColumns((prev) =>
      resetColumnsForTab(prev, selectedTab, canonicalColumns),
    );
    const gridRefs =
      selectedTab === "spans"
        ? [primarySpanGridRef, compareSpanGridRef]
        : [
            primaryTraceGridRef,
            compareTraceGridRef,
            primaryCallLogsGridRef,
            compareCallLogsGridRef,
          ];
    gridRefs.forEach((ref) =>
      withGridRefApi(ref, (api) => api.resetColumnState?.()),
    );
    try {
      if (displayStorageKey) localStorage.removeItem(displayStorageKey);
    } catch {
      /* noop */
    }
    dropStoredFilters();
    // Filters still applied are no longer the saved ones: offer Save again.
    setFilterChipsSaved(false);
    enqueueSnackbar("View reset to defaults", { variant: "info" });
  }, [
    selectedTab,
    displayStorageKey,
    dropStoredFilters,
    activeViewConfig,
    setActiveViewConfig,
  ]);

  // Eval filter chips — drives the Filter button's red "active" dot.
  // Keep this scoped to extraFilters only; date/column changes should NOT
  // light up the Filter button (those have their own affordances).
  const hasActiveFilter = useMemo(
    () => extraFilters?.length > 0,
    [extraFilters],
  );

  // "Save view" button is a convenience affordance for a custom saved view
  // that has been modified. On a default tab, the "+" button alone handles
  // save-as-new — we don't want Save view cluttering the toolbar there.
  const canSaveView = useMemo(() => {
    if (!activeViewConfig) return false;
    // Still hydrating → transient mismatches aren't user edits.
    if (isHydratingView) return false;

    const baselineDisplay = activeViewConfig.display || {};
    const baselineExtraFilters = hydrateProjectFilterList(
      activeViewConfig.extra_filters,
    );
    const baselineColumnFilters = hydrateProjectFilterList(
      activeViewConfig.filters,
    );

    // Compare against the view's own tab type (selectedTab can point at the
    // other table mid cross-type switch and falsely flag dirty).
    const savedColIds = Array.isArray(baselineDisplay.columnState)
      ? baselineDisplay.columnState.map((c) => c?.colId)
      : [];
    const viewTabType = savedColIds.includes("span_name")
      ? "spans"
      : savedColIds.includes("trace_name")
        ? "trace"
        : selectedTab;
    const viewSlotKey =
      viewTabType === "spans" ? "primary-spans" : "primary-trace";

    if (!filtersContentEqual(extraFilters, baselineExtraFilters)) return true;

    const currentDate =
      viewTabType === "trace" ? primaryTraceDateFilter : primarySpanDateFilter;
    if (!dateFilterEqual(currentDate, baselineDisplay.dateFilter)) return true;

    const columnFilters =
      viewTabType === "trace" ? primaryTraceFilters : primarySpanFilters;
    if (!filtersContentEqual(columnFilters, baselineColumnFilters)) return true;

    // Compare-mode state is persisted by buildViewConfig only while compare
    // is on, so only edits made in compare mode can diverge from the saved
    // view. Check the same three fields the config writes.
    if (showCompare) {
      const compareFilters =
        viewTabType === "trace" ? compareTraceFilters : compareSpansFilters;
      if (
        !filtersContentEqual(
          compareFilters,
          hydrateProjectFilterList(activeViewConfig.compare_filters),
        )
      ) {
        return true;
      }
      if (
        !filtersContentEqual(
          compareExtraFilters,
          hydrateProjectFilterList(activeViewConfig.compare_extra_filters),
        )
      ) {
        return true;
      }
      // A view saved before compare mode has no compare_date_filter; the
      // live default range is not a user edit in that case.
      if (
        activeViewConfig.compare_date_filter !== undefined &&
        !dateFilterEqual(
          viewTabType === "trace"
            ? compareTraceDateFilter
            : compareSpansDateFilter,
          activeViewConfig.compare_date_filter,
        )
      ) {
        return true;
      }
    }

    if (
      baselineDisplay.viewMode !== undefined &&
      baselineDisplay.viewMode !== viewMode
    ) {
      return true;
    }
    if (
      baselineDisplay.cellHeight !== undefined &&
      baselineDisplay.cellHeight !== cellHeight
    ) {
      return true;
    }
    if (
      baselineDisplay.showErrors !== undefined &&
      baselineDisplay.showErrors !== showErrors
    ) {
      return true;
    }
    if (
      baselineDisplay.showNonAnnotated !== undefined &&
      baselineDisplay.showNonAnnotated !== showNonAnnotated
    ) {
      return true;
    }
    if (
      baselineDisplay.showCompare !== undefined &&
      baselineDisplay.showCompare !== showCompare
    ) {
      return true;
    }
    if (
      baselineDisplay.hasEvalFilter !== undefined &&
      baselineDisplay.hasEvalFilter !== hasEvalFilter
    ) {
      return true;
    }
    // Did the user show/hide a regular column since the saved view?
    if (
      isColumnVisibilityDirty(columns[viewSlotKey], baselineDisplay.columnState)
    ) {
      return true;
    }
    // Did the user reorder columns (or move the custom-columns group)?
    if (isColumnOrderDirty(columns[viewSlotKey], baselineDisplay.columnState)) {
      return true;
    }
    // Custom columns: did the user add/remove a custom column since the
    // saved view? Compare by id, not deep shape.
    const baselineCustom = Array.isArray(baselineDisplay.customColumns)
      ? baselineDisplay.customColumns
      : [];
    const currentCustom = (columns[viewSlotKey] || []).filter(
      (c) => c?.groupBy === "Custom Columns",
    );
    if (currentCustom.length !== baselineCustom.length) return true;
    if (currentCustom.length > 0) {
      const baselineIds = new Set(baselineCustom.map((c) => c?.id));
      for (const col of currentCustom) {
        if (!baselineIds.has(col?.id)) return true;
      }
    }
    if (
      !displayTemplatesEqual(displayTemplate, activeViewConfig.display_template)
    ) {
      return true;
    }
    return false;
  }, [
    activeViewConfig,
    displayTemplate,
    hydrateProjectFilterList,
    extraFilters,
    selectedTab,
    primaryTraceDateFilter,
    primarySpanDateFilter,
    primaryTraceFilters,
    primarySpanFilters,
    compareTraceFilters,
    compareSpansFilters,
    compareTraceDateFilter,
    compareSpansDateFilter,
    compareExtraFilters,
    viewMode,
    cellHeight,
    showErrors,
    showNonAnnotated,
    showCompare,
    hasEvalFilter,
    columns,
    isHydratingView,
  ]);

  // Defer the visibility signal so a view-switch doesn't briefly flip
  // canSaveView true if the baseline trails the filter state by a render.
  const canSaveViewDeferred = useDeferredValue(canSaveView);
  useEffect(() => {
    const draft = canSaveViewDeferred ? buildViewConfig() : null;
    if (!_.isEqual(useTabStore.getState().dirtyConfig, draft))
      useTabStore.getState().setDirtyConfig(draft);
  }, [canSaveViewDeferred, buildViewConfig]);
  useEffect(() => {
    if (!canSaveViewDeferred) return undefined;
    const warn = (event) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [canSaveViewDeferred]);

  const currentGridRef = useMemo(() => {
    if (selectedGraph === "primary" && selectedTab === "trace") {
      return primaryTraceGridRef;
    }
    if (selectedGraph === "primary" && selectedTab === "spans") {
      return primarySpanGridRef;
    }
    if (selectedGraph === "compare" && selectedTab === "trace") {
      return compareTraceGridRef;
    }
    if (selectedGraph === "compare" && selectedTab === "spans") {
      return compareSpanGridRef;
    }
    return null;
  }, [selectedGraph, selectedTab]);

  // Skill traces in Observe (SKILL-TRACES §7.1, lane ST9), behind skillTraces.
  // The cohort strip counts exactly the request the trace list sends.
  const primaryTraceListFilters = useMemo(
    () =>
      toBackendFilters([
        ...primaryTraceValidatedFilters,
        ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
        ...extraFilters,
        ...metricFilters,
      ]),
    [primaryTraceValidatedFilters, hasEvalFilter, extraFilters, metricFilters],
  );
  const skillCohortWindow = useMemo(() => {
    const [start, end] = primaryTraceDateFilter?.dateFilter || [];
    const from = start ? new Date(start) : null;
    const to = end ? new Date(end) : null;
    if (
      !from ||
      !to ||
      Number.isNaN(from.getTime()) ||
      Number.isNaN(to.getTime())
    ) {
      return null;
    }
    return { from: from.toISOString(), to: to.toISOString() };
  }, [primaryTraceDateFilter]);
  // The filter panel's Skills pickers (File read among them) list values for
  // the range of the list the panel is editing, not a fixed last 7 days.
  const skillValueRange = useMemo(() => {
    const panelDates = filterPanelDateFilter({
      tab: selectedTab,
      target: filterTarget,
      primaryTrace: primaryTraceDateFilter,
      primarySpans: primarySpanDateFilter,
      compareTrace: compareTraceDateFilter,
      compareSpans: compareSpansDateFilter,
    });
    return observeRange(panelDates);
  }, [
    selectedTab,
    filterTarget,
    primaryTraceDateFilter,
    primarySpanDateFilter,
    compareTraceDateFilter,
    compareSpansDateFilter,
  ]);
  const extraFiltersSignature = useMemo(
    () => filtersSignature(toBackendFilters(extraFilters)),
    [extraFilters],
  );
  // The source bar is presentational: it shows while the list still holds
  // exactly the filters the link applied, and disappears once they change.
  const currentDateKey = JSON.stringify(
    primaryTraceDateFilter?.dateFilter ?? null,
  );
  const showSkillSourceBar =
    skillTracesEnabled &&
    !showCompare &&
    Boolean(
      (skillLink.unreadable || skillLink.source) &&
        skillLink.signature &&
        skillLink.signature === extraFiltersSignature &&
        skillLink.dateKey === currentDateKey,
    );
  const runtimeLatencySort =
    showSkillSourceBar &&
    !skillLink.unreadable &&
    selectedTab === "trace" &&
    supportsRuntimeLatencySort(
      observeId,
      skillLink.sort,
      primaryTraceListFilters,
    )
      ? skillLink.sort
      : null;
  // The source bar's before/after switch. Navigating to the same route does
  // not remount this view, so re-seed the filters, dates and source from the
  // other side's §6.6 link here, then put its URL in the address bar so Back
  // returns to the side the person came from.
  const handleSkillSourceSwitch = useCallback(
    ({ href, link }) => {
      const from = new Date(link?.from);
      const to = new Date(link?.to);
      const { rows, rejected } = hydrateFiltersWithSkills(
        link?.filters ?? link?.items,
        {
          createId: getRandomId,
          hydrateOthers: hydrateStoredFilterList,
          strict: true,
        },
      );
      if (
        rejected > 0 ||
        !rows.length ||
        Number.isNaN(from.getTime()) ||
        Number.isNaN(to.getTime()) ||
        from >= to
      ) {
        // Keep the current list and say the other side couldn't be opened.
        setSkillLink((prev) => ({
          ...prev,
          unreadable: true,
          signature: extraFiltersSignature,
          dateKey: currentDateKey,
        }));
        return;
      }
      const dateFilter =
        link.sort?.column_id === "latency" && link.sort.direction === "desc"
          ? [link.from, link.to]
          : [formatDate(from), formatDate(to)];
      setExtraFilters(rows);
      setPrimaryTraceDateFilter((prev) => ({
        ...prev,
        dateFilter,
        dateOption: "Custom",
      }));
      setSkillLink({
        source: parseSkillSource(link.source) ?? skillLink.source,
        sort: parseLinkSort(link.sort),
        signature: filtersSignature(toBackendFilters(rows)),
        dateKey: JSON.stringify(dateFilter),
        unreadable: false,
      });
      if (href) navigate(href);
    },
    [
      currentDateKey,
      extraFiltersSignature,
      navigate,
      setExtraFilters,
      setPrimaryTraceDateFilter,
      skillLink.source,
    ],
  );
  // The Skills column is shown by default only when the project has skill
  // loads in the window, once per project in this browser, and never inside
  // a saved view (SKILL-TRACES §7.1, UX-12).
  const handleSkillLinksExist = useCallback(
    (exists) => {
      if (!exists || !skillTracesEnabled || activeViewTabId || !observeId) {
        return;
      }
      const offeredKey = `observe-skills-column-offered:${observeId}`;
      let alreadyOffered = false;
      try {
        alreadyOffered = localStorage.getItem(offeredKey) === "1";
      } catch {
        alreadyOffered = false;
      }
      if (alreadyOffered) return;
      setColumns((prev) =>
        withDefaultSkillsColumn(prev, {
          exists,
          savedView: Boolean(activeViewTabId),
          alreadyOffered,
        }),
      );
      try {
        localStorage.setItem(offeredKey, "1");
      } catch {
        /* per-browser convenience only */
      }
    },
    [activeViewTabId, observeId, skillTracesEnabled],
  );
  const skillColumnChoices = !skillTracesEnabled
    ? undefined
    : selectedTab === "trace"
      ? SKILL_TRACE_COLUMNS
      : selectedTab === "spans"
        ? SKILL_SPAN_COLUMNS
        : undefined;
  const resolveSkillChipLabels =
    skillTracesEnabled && hasSkillFilter(extraFilters);
  const chipLabelMap = useMemo(
    () =>
      resolveSkillChipLabels &&
      skillFilterLabels &&
      Object.keys(skillFilterLabels).length
        ? { ...filterChipLabelMap, ...skillFilterLabels }
        : filterChipLabelMap,
    [filterChipLabelMap, resolveSkillChipLabels, skillFilterLabels],
  );
  const showSkillCohortStrip =
    skillTracesEnabled &&
    !showCompare &&
    !isUserMode &&
    selectedTab === "trace" &&
    Boolean(observeId && skillCohortWindow) &&
    hasSkillFilter(primaryTraceListFilters);

  return (
    <Box sx={{ paddingX: theme.spacing(2) }}>
      <Helmet>
        <title>Observe - LLM Tracing</title>
      </Helmet>
      {/* Old date/filter/compare controls — hidden, replaced by ObserveToolbar */}
      <Box
        sx={{
          paddingY: theme.spacing(2),
          display: "none",
          flexDirection: "column",
          gap: theme.spacing(2.5),
          position: "sticky",
          zIndex: 100,
          top: 0,
          backgroundColor: "background.paper",
        }}
      >
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: theme.spacing(2),
          }}
        >
          {/* Normal Mode */}
          {!showCompare ? (
            <Box
              display="flex"
              justifyContent="space-between"
              alignItems="center"
              gap={theme.spacing(2)}
            >
              {/* Left Side - Primary Controls */}
              <Box display="flex" alignItems="center">
                <FilterErrorBoundary>
                  <TracingControls
                    dateFilter={
                      selectedTab === "trace"
                        ? primaryTraceDateFilter
                        : primarySpanDateFilter
                    }
                    setDateFilter={
                      selectedTab === "trace"
                        ? setPrimaryTraceDateFilter
                        : setPrimarySpanDateFilter
                    }
                    observeId={observeId}
                  />
                </FilterErrorBoundary>

                {/* Refresh */}
                {/* <Button
                  onClick={primaryRefreshFn}
                  sx={{
                    minWidth: "fit-content",
                    whiteSpace: "nowrap",
                  }}
                >
                  <Box
                    sx={{
                      width: 20,
                      height: 20,
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "center",
                      mr: 1, // spacing between icon and text
                    }}
                  >
                    {loading && latestActive ? (
                      <CircularProgress size={16} />
                    ) : (
                      <Iconify width={18} icon="solar:refresh-linear" />
                    )}
                  </Box>

                  <Typography typography="s1" fontWeight="fontWeightRegular">
                    Refresh
                  </Typography>
                </Button> */}
              </Box>
              {/* Filter Button */}
              <Box sx={{ display: "flex", alignItems: "center", gap: "12px" }}>
                {projectSource === PROJECT_SOURCE.SIMULATOR &&
                  !restrictSimulateToEnvironments && (
                    <CustomTooltip
                      show={!canAddScenarios}
                      title={REPLAY_VIEWER_REASON}
                      placement="bottom"
                      arrow
                      size="small"
                      type="black"
                    >
                      <span>
                        <LoadingButton
                          color={
                            selectedCallIds.length > 0 ? "primary" : "inherit"
                          }
                          loading={isCreatingReplaySessions}
                          startIcon={
                            <SvgColor
                              src="/assets/icons/navbar/ic_get_started.svg"
                              width={14}
                            />
                          }
                          onClick={() => {
                            if (openReplaySessionDrawer[REPLAY_MODULES.TRACES]) {
                              setIsReplayDrawerCollapsed(
                                REPLAY_MODULES.TRACES,
                                false,
                              );
                              return;
                            }
                            createReplaySessions(
                              {
                                project_id: observeId,
                                replay_type: REPLAY_MODULES.TRACES,
                                ids: selectedCallIds,
                                select_all: false,
                              },
                              {
                                onSuccess: (data) => {
                                  useSessionsGridStore
                                    .getState()
                                    .setToggledNodes(selectedCallIds);
                                  setCreatedReplay(data?.data?.result);
                                  setReplayType(REPLAY_TYPES.NEW_GROUP);
                                  setOpenReplaySessionDrawer(
                                    REPLAY_MODULES.TRACES,
                                    true,
                                  );
                                },
                              },
                            );
                          }}
                          size="small"
                          variant="outlined"
                          disabled={
                            !canAddScenarios ||
                            selectedCallIds.length === 0 ||
                            Object.values(openReplaySessionDrawer).some(
                              (open) => open,
                            )
                          }
                        >
                          {`Replay Call${selectedCallIds.length !== 1 ? "s" : ""} (${selectedCallIds.length})`}
                        </LoadingButton>
                      </span>
                    </CustomTooltip>
                  )}
                <Button
                  sx={{
                    minWidth: "fit-content",
                    ml: 1,
                    whiteSpace: "nowrap",
                  }}
                  variant="outlined"
                  size="small"
                  startIcon={
                    hasActiveFilter ? (
                      <Badge variant="dot" color="error" overlap="circular">
                        <SvgColor
                          src="/assets/icons/components/ic_newfilter.svg"
                          width="18px"
                          sx={{ color: "text.primary" }}
                        />
                      </Badge>
                    ) : (
                      <SvgColor
                        src="/assets/icons/components/ic_newfilter.svg"
                        width="18px"
                        sx={{ color: "text.primary" }}
                      />
                    )
                  }
                  onClick={() => setIsPrimaryFilterOpen(!isPrimaryFilterOpen)}
                >
                  <Typography typography="s2_1" fontWeight={"fontWeightMedium"}>
                    {isPrimaryFilterOpen ? "Hide filter" : "Add filter"}
                  </Typography>
                </Button>

                <CustomTooltip
                  show={true}
                  title="To compare two metrics or the same metric across different time ranges"
                  placement="bottom"
                  arrow
                  size="small"
                  type="black"
                  slotProps={{
                    popper: {
                      modifiers: [
                        {
                          name: "preventOverflow",
                          options: {
                            boundary: "viewport",
                          },
                        },
                      ],
                    },
                  }}
                >
                  <Button
                    variant="outlined"
                    color="primary"
                    size="small"
                    onClick={() => {
                      setShowCompare(true);
                      setAutoSizeAllCols(false);
                      trackEvent(Events.pObserveCompareRunClicked, {
                        [PropertyName.id]: observeId,
                      });
                    }}
                    startIcon={
                      <Iconify icon="solar:transfer-horizontal-linear" />
                    }
                  >
                    Compare
                  </Button>
                </CustomTooltip>
              </Box>
            </Box>
          ) : (
            <Box display="flex" justifyContent="space-between">
              <Box display="flex" alignItems="center" gap="12px">
                <Box display="flex" alignItems="center" gap="12px" flex={1}>
                  <Box
                    sx={() => {
                      const { tagBackground: bg, tagForeground: text } =
                        getUniqueColorPalette(1);
                      return {
                        width: theme.spacing(3),
                        height: theme.spacing(3.125),
                        borderRadius: theme.spacing(0.5),
                        backgroundColor: bg,
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "center",
                        fontSize: 11,
                        fontWeight: 600,
                        color: text,
                      };
                    }}
                  >
                    A
                  </Box>
                  <FilterErrorBoundary>
                    <TracingControls
                      dateFilter={
                        selectedTab === "trace"
                          ? primaryTraceDateFilter
                          : primarySpanDateFilter
                      }
                      setDateFilter={
                        selectedTab === "trace"
                          ? setPrimaryTraceDateFilter
                          : setPrimarySpanDateFilter
                      }
                      observeId={observeId}
                    />
                  </FilterErrorBoundary>
                </Box>
                <Typography typography="s2" color="text.primary">
                  vs
                </Typography>
                <Box display="flex" alignItems="center" gap="12px" flex={1}>
                  <Box
                    sx={() => {
                      const { tagBackground: bg, tagForeground: text } =
                        getUniqueColorPalette(3);
                      return {
                        width: theme.spacing(3),
                        height: theme.spacing(3.125),
                        borderRadius: theme.spacing(0.5),
                        backgroundColor: bg,
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "center",
                        fontSize: 11,
                        fontWeight: 600,
                        color: text,
                      };
                    }}
                  >
                    B
                  </Box>

                  <FilterErrorBoundary>
                    <TracingControls
                      dateFilter={
                        selectedTab === "trace"
                          ? compareTraceDateFilter
                          : compareSpansDateFilter
                      }
                      setDateFilter={
                        selectedTab === "trace"
                          ? setCompareTraceDateFilter
                          : setCompareSpansDateFilter
                      }
                      observeId={observeId}
                    />
                  </FilterErrorBoundary>
                </Box>
              </Box>
              <Box display="flex" alignItems="center" gap={theme.spacing(2)}>
                <ObserveIconButton
                  onClick={() => setIsPrimaryFilterOpen(!isPrimaryFilterOpen)}
                  size="small"
                >
                  {hasActiveFilter ? (
                    <Badge variant="dot" color="error">
                      <SvgColor
                        src="/assets/icons/components/ic_newfilter.svg"
                        sx={{
                          color: "text.primary",
                          width: "18px",
                          height: "18px",
                        }}
                      />
                    </Badge>
                  ) : (
                    <SvgColor
                      src="/assets/icons/components/ic_newfilter.svg"
                      sx={{
                        color: "text.primary",
                        width: "18px",
                        height: "18px",
                      }}
                    />
                  )}
                </ObserveIconButton>

                {/* <ObserveIconButton
                  onClick={primaryRefreshFn}
                  size="small"
                >
                  {loading && latestActive ? (
                    <CircularProgress size={16} />
                  ) : (
                    <Iconify icon="solar:refresh-linear" />
                  )}
                </ObserveIconButton> */}

                <ObserveIconButton
                  onClick={() => {
                    setShowCompare(false);
                    setAutoSizeAllCols(false);
                  }}
                  size="small"
                >
                  <Iconify
                    icon="solar:close-linear"
                    sx={{ color: "text.disabled" }}
                  />
                </ObserveIconButton>
              </Box>
            </Box>
          )}
        </Box>
      </Box>
      <Suspense fallback={null}>
        {resolveSkillChipLabels && (
          <SkillFilterLabelsProbe
            projectId={observeId}
            from={skillCohortWindow?.from}
            to={skillCohortWindow?.to}
            filters={extraFilters}
            source={skillLink.source}
            onChange={setSkillFilterLabels}
          />
        )}
        {showSkillSourceBar && (
          <SkillSourceBar
            source={skillLink.unreadable ? null : skillLink.source}
            sortNotApplied={Boolean(skillLink.sort && !runtimeLatencySort)}
            linkUnreadable={skillLink.unreadable}
            onSwitch={handleSkillSourceSwitch}
          />
        )}
        {showSkillCohortStrip && (
          <SkillCohortStrip
            projectId={observeId}
            filters={primaryTraceListFilters}
            from={skillCohortWindow.from}
            to={skillCohortWindow.to}
          />
        )}
      </Suspense>
      {/* Opened from a topic: "Topic is <name> ×", its count and the way
          back to the topic page. */}
      {!isUserMode && selectedTab === "trace" && (
        <TopicFilterBar list="traces" />
      )}
      {/* Active filter chips — hidden in compare mode (chips are inline on each graph) */}
      {!showCompare && (
        <FilterChips
          extraFilters={extraFilters.map((f) => ({
            ...f,
            display_name:
              f.display_name ||
              primaryFilterDefinition?.find((c) => c.propertyId === f.column_id)
                ?.propertyName,
          }))}
          fieldLabelMap={chipLabelMap}
          onRemoveFilter={(idx) => {
            // Chips are keyed by array index, so any removal re-mounts the
            // later chips and invalidates a chip-anchored popover ref.
            // Clear it so the popover falls back to the toolbar button anchor.
            setExternalFilterAnchor(null);
            handleChipRemoveFilter(idx);
          }}
          onRemoveFilters={(indices) => {
            // A Skill chip is one correlation group of several items.
            setExternalFilterAnchor(null);
            startObserveFilterTimer("chip_remove");
            const next = removeExtraFiltersAndSyncStorage(
              extraFilters,
              indices,
              clearableFiltersKey(),
            );
            setExtraFilters(next);
          }}
          onClearAll={() => {
            setExternalFilterAnchor(null);
            handleChipClearFilters();
            dropStoredFilters();
          }}
          onAddFilter={(anchorEl) => {
            setFilterTarget("primary");
            setExternalFilterAnchor(anchorEl || null);
            setIsPrimaryFilterOpen(true);
          }}
          onChipClick={(_idx, anchorEl) => {
            setFilterTarget("primary");
            setExternalFilterAnchor(anchorEl || null);
            setIsPrimaryFilterOpen(true);
          }}
          // Saved filters stay visible and clearable; only Save goes. On a
          // saved view it goes once the server has stored them.
          onSave={
            filterChipsSaved || !canSaveFilters
              ? undefined
              : () => {
                  if (activeViewTabId) {
                    saveFiltersToActiveView();
                    return;
                  }
                  setFilterChipsSaved(true);
                  try {
                    filtersStorageKey &&
                      localStorage.setItem(
                        filtersStorageKey,
                        JSON.stringify({
                          tabType: selectedTab,
                          filters: serializeTraceFiltersForPersistence(
                            selectedTab === "trace"
                              ? primaryTraceFilters
                              : primarySpanFilters,
                          ),
                          extra_filters:
                            serializeTraceFiltersForPersistence(extraFilters),
                        }),
                      );
                  } catch {
                    /* quota exceeded */
                  }
                  enqueueSnackbar("Filters saved", { variant: "success" });
                }
          }
        />
      )}
      {/* Compare mode: show Clear/Save buttons at top when any graph has filters */}
      {showCompare &&
        (extraFilters?.length > 0 || compareExtraFilters?.length > 0) && (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "flex-end",
              gap: 1,
              px: 2,
              py: 0.5,
            }}
          >
            <Button
              size="small"
              onClick={() => {
                setExtraFilters([]);
                setCompareExtraFilters([]);
                dropStoredFilters();
              }}
              sx={{
                color: "text.secondary",
                minWidth: "auto",
                p: 0,
                "&:hover": { color: "text.primary", bgcolor: "transparent" },
              }}
            >
              Clear
            </Button>
            {canSaveFilters && (
              <Button
                size="small"
                onClick={() => {
                  if (activeViewTabId) {
                    saveFiltersToActiveView();
                    return;
                  }
                  setFilterChipsSaved(true);
                  try {
                    filtersStorageKey &&
                      localStorage.setItem(
                        filtersStorageKey,
                        JSON.stringify({
                          tabType: selectedTab,
                          showCompare: true,
                          filters: serializeTraceFiltersForPersistence(
                            selectedTab === "trace"
                              ? primaryTraceFilters
                              : primarySpanFilters,
                          ),
                          compare_filters: serializeTraceFiltersForPersistence(
                            selectedTab === "trace"
                              ? compareTraceFilters
                              : compareSpansFilters,
                          ),
                          compare_date_filter:
                            selectedTab === "trace"
                              ? compareTraceDateFilter
                              : compareSpansDateFilter,
                          extra_filters:
                            serializeTraceFiltersForPersistence(extraFilters),
                          compare_extra_filters:
                            serializeTraceFiltersForPersistence(
                              compareExtraFilters,
                            ),
                        }),
                      );
                  } catch {
                    /* quota exceeded */
                  }
                  enqueueSnackbar("Filters saved", { variant: "success" });
                }}
                sx={{
                  color: "text.link",
                  minWidth: "auto",
                  p: 0,
                  "&:hover": { bgcolor: "transparent" },
                }}
              >
                Save
              </Button>
            )}
          </Box>
        )}
      <Box
        sx={{
          display: "flex",
          gap: theme.spacing(2),
          flexDirection: "column",
          overflow: "hidden",
          position: "relative",
        }}
        ref={graphBoxRef}
      >
        {/* Graph section — lazy loaded */}
        <Suspense
          fallback={
            <Box
              sx={{
                height: 120,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
              }}
            >
              <ContentSkeleton variant="panel" />
            </Box>
          }
        >
          {/* Primary Graph — dual-axis bars + line. Hidden in user mode
              (PrimaryGraph requires observeId for its query). */}
          {effectiveViewMode === "graph" && !isUserMode && (
            <>
              <PrimaryGraph
                allowSkillSplit={
                  skillTracesEnabled &&
                  selectedTab === "trace" &&
                  traceGraphObserveType !== "voice"
                }
                filters={
                  selectedTab === "trace"
                    ? primaryTraceValidatedFilters
                    : primarySpanValidatedFilters
                }
                extraFilters={extraFilters}
                metricFilters={metricFilters}
                dateFilter={
                  selectedTab === "trace"
                    ? primaryTraceDateFilter
                    : primarySpanDateFilter
                }
                setDateFilter={
                  selectedTab === "trace"
                    ? setPrimaryTraceDateFilter
                    : setPrimarySpanDateFilter
                }
                selectedInterval={selectedPrimaryInterval}
                hasEvalFilter={hasEvalFilter}
                showDateFilter={showCompare}
                observeIdOverride={observeId}
                graphEndpoint={
                  selectedTab === "spans"
                    ? endpoints.project.getSpanGraphData()
                    : endpoints.project.getTraceGraphData()
                }
                observeType={traceGraphObserveType}
                removeSimulationCalls={!!excludeSimulationCalls}
                topic={listTopic}
                onFilterToggle={
                  showCompare
                    ? (e) => handleCompareFilterToggle(e, "primary")
                    : undefined
                }
                hasActiveFilter={showCompare && extraFilters?.length > 0}
                trafficLabel={selectedTab === "spans" ? "spans" : "traces"}
              />
              {showCompare && (
                <PrimaryGraph
                  allowSkillSplit={
                    skillTracesEnabled &&
                    selectedTab === "trace" &&
                    traceGraphObserveType !== "voice"
                  }
                  filters={
                    selectedTab === "trace"
                      ? compareTraceValidatedFilters
                      : compareSpansValidatedFilters
                  }
                  extraFilters={compareExtraFilters}
                  metricFilters={metricFilters}
                  dateFilter={
                    selectedTab === "trace"
                      ? compareTraceDateFilter
                      : compareSpansDateFilter
                  }
                  setDateFilter={
                    selectedTab === "trace"
                      ? setCompareTraceDateFilter
                      : setCompareSpansDateFilter
                  }
                  selectedInterval={selectedSecondaryInterval}
                  hasEvalFilter={hasEvalFilter}
                  graphLabel="Compare Graph"
                  showDateFilter
                  observeIdOverride={observeId}
                  graphEndpoint={
                    selectedTab === "spans"
                      ? endpoints.project.getSpanGraphData()
                      : endpoints.project.getTraceGraphData()
                  }
                  observeType={traceGraphObserveType}
                  removeSimulationCalls={!!excludeSimulationCalls}
                  topic={listTopic}
                  onFilterToggle={(e) =>
                    handleCompareFilterToggle(e, "compare")
                  }
                  hasActiveFilter={compareExtraFilters?.length > 0}
                  lineColorOverride={
                    theme.palette.mode === "dark"
                      ? "rgba(245, 166, 147, 0.85)"
                      : "rgba(230, 120, 100, 0.70)"
                  }
                  barColorOverride={
                    theme.palette.mode === "dark"
                      ? "rgba(220, 160, 130, 0.30)"
                      : "rgba(230, 170, 147, 0.25)"
                  }
                  trafficLabel={selectedTab === "spans" ? "spans" : "traces"}
                />
              )}
            </>
          )}

          {/* Agent Graph — DAG visualization */}
          {effectiveViewMode === "agentGraph" && (
            <>
              <Box sx={{ mx: 2, my: 1 }}>
                {showCompare && (
                  <CompareGraphHeader
                    compareType="primary"
                    dateFilter={
                      selectedTab === "trace"
                        ? primaryTraceDateFilter
                        : primarySpanDateFilter
                    }
                    setDateFilter={
                      selectedTab === "trace"
                        ? setPrimaryTraceDateFilter
                        : setPrimarySpanDateFilter
                    }
                    onFilterToggle={(e) =>
                      handleCompareFilterToggle(e, "primary")
                    }
                    hasActiveFilter={extraFilters?.length > 0}
                    extraFilters={extraFilters}
                    fieldLabelMap={filterChipLabelMap}
                    onRemoveFilter={handleChipRemoveFilter}
                    onClearFilters={handleChipClearFilters}
                  />
                )}
                <Box sx={{ height: 220 }}>
                  <AgentGraph
                    data={agentGraphData}
                    isLoading={isAgentGraphLoading}
                    isError={isAgentGraphError}
                    refusal={agentGraphRefusal}
                    pollingPaused={isAgentGraphPollingPaused}
                    onNodeClick={handleAgentNodeClick}
                  />
                </Box>
              </Box>
              {showCompare && (
                <Box sx={{ mx: 2, my: 1 }}>
                  <CompareGraphHeader
                    compareType="compare"
                    dateFilter={
                      selectedTab === "trace"
                        ? compareTraceDateFilter
                        : compareSpansDateFilter
                    }
                    setDateFilter={
                      selectedTab === "trace"
                        ? setCompareTraceDateFilter
                        : setCompareSpansDateFilter
                    }
                    onFilterToggle={(e) =>
                      handleCompareFilterToggle(e, "compare")
                    }
                    hasActiveFilter={compareExtraFilters?.length > 0}
                    extraFilters={compareExtraFilters}
                    fieldLabelMap={filterChipLabelMap}
                    onRemoveFilter={(idx) =>
                      setCompareExtraFilters((prev) =>
                        prev.filter((_, i) => i !== idx),
                      )
                    }
                    onClearFilters={() => setCompareExtraFilters([])}
                  />
                  <CompareAgentGraph
                    projectId={compareAgentGraphProjectId}
                    filters={compareAgentGraphFilters}
                    topic={listTopic}
                    observeType={agentGraphObserveType}
                    onNodeClick={handleCompareAgentNodeClick}
                  />
                </Box>
              )}
            </>
          )}

          {/* Agent Path — path-style flow over exact recorded topology */}
          {effectiveViewMode === "agentPath" && (
            <>
              <Box>
                {showCompare && (
                  <Box sx={{ mx: 2, mt: 1 }}>
                    <CompareGraphHeader
                      compareType="primary"
                      dateFilter={
                        selectedTab === "trace"
                          ? primaryTraceDateFilter
                          : primarySpanDateFilter
                      }
                      setDateFilter={
                        selectedTab === "trace"
                          ? setPrimaryTraceDateFilter
                          : setPrimarySpanDateFilter
                      }
                      onFilterToggle={(e) =>
                        handleCompareFilterToggle(e, "primary")
                      }
                      hasActiveFilter={extraFilters?.length > 0}
                      extraFilters={extraFilters}
                      fieldLabelMap={filterChipLabelMap}
                      onRemoveFilter={(idx) =>
                        setExtraFilters((prev) =>
                          prev.filter((_, i) => i !== idx),
                        )
                      }
                      onClearFilters={() => setExtraFilters([])}
                    />
                  </Box>
                )}
                <AgentPath
                  data={agentGraphData}
                  isLoading={isAgentGraphLoading}
                  isError={isAgentGraphError}
                  refusal={agentGraphRefusal}
                  pollingPaused={isAgentGraphPollingPaused}
                  onNodeClick={handleAgentNodeClick}
                />
              </Box>
              {showCompare && (
                <Box>
                  <Box sx={{ mx: 2, mt: 1 }}>
                    <CompareGraphHeader
                      compareType="compare"
                      dateFilter={
                        selectedTab === "trace"
                          ? compareTraceDateFilter
                          : compareSpansDateFilter
                      }
                      setDateFilter={
                        selectedTab === "trace"
                          ? setCompareTraceDateFilter
                          : setCompareSpansDateFilter
                      }
                      onFilterToggle={(e) =>
                        handleCompareFilterToggle(e, "compare")
                      }
                      hasActiveFilter={compareExtraFilters?.length > 0}
                      extraFilters={compareExtraFilters}
                      fieldLabelMap={filterChipLabelMap}
                      onRemoveFilter={(idx) =>
                        setCompareExtraFilters((prev) =>
                          prev.filter((_, i) => i !== idx),
                        )
                      }
                      onClearFilters={() => setCompareExtraFilters([])}
                    />
                  </Box>
                  <AgentPath
                    data={compareAgentPathData}
                    isLoading={isCompareAgentPathLoading}
                    isError={isCompareAgentPathError}
                    refusal={compareAgentPathRefusal}
                    pollingPaused={isCompareAgentPathPollingPaused}
                    onNodeClick={handleCompareAgentNodeClick}
                  />
                </Box>
              )}
            </>
          )}
        </Suspense>
      </Box>

      <Box sx={{ paddingY: theme.spacing(1) }}>
        <Box>
          <ShowComponent condition={showCompare}>
            <Box
              sx={{
                borderBottom: 1,
                borderColor: "divider",
                pl: theme.spacing(2.5),
              }}
            >
              <Tabs
                value={selectedGraph}
                onChange={(e, value) => {
                  setAutoSizeAllCols(false);
                  setSelectedGraph(value);
                  resetSpanGridStore();
                  resetTraceGridStore();
                }}
                aria-label="changes tabs"
                textColor="primary"
                sx={{
                  boxShadow: "none",
                  "& .MuiTab-root": {
                    margin: "0 !important",
                  },
                }}
              >
                <Tab
                  sx={{
                    margin: theme.spacing(0),
                  }}
                  label={getObservePaneTabLabel(effectiveViewMode, "primary")}
                  value="primary"
                />
                <Tab
                  sx={{
                    margin: theme.spacing(0),
                  }}
                  label={getObservePaneTabLabel(effectiveViewMode, "compare")}
                  value="compare"
                />
              </Tabs>
            </Box>
          </ShowComponent>
          <>
            <ConflictDialog
              open={Boolean(viewConflict)}
              viewName={activeSavedView?.name}
              onClose={() => setViewConflict(null)}
              onSaveCopy={() => {
                setViewConflict(null);
                handleSaveAsNewView();
              }}
              onReload={() => {
                loadedViewRef.current = viewConflict;
                setActiveViewConfig(viewConflict.config);
                useTabStore.getState().clearDirty();
                setViewConflict(null);
                refreshSavedViews();
              }}
            />
            {saveTransportError && (
              <Alert
                severity="error"
                action={
                  <Button
                    onClick={handleSaveView}
                    disabled={isUpdatingSavedView || isUpdatingWorkspaceView}
                  >
                    Retry
                  </Button>
                }
              >
                Could not save this view. Your unsaved changes are kept.
              </Alert>
            )}
            {/* Toolbar */}
            <ObserveToolbar
              dateLabel={dateLabel}
              dateFilter={
                selectedTab === "trace"
                  ? primaryTraceDateFilter
                  : primarySpanDateFilter
              }
              setDateFilter={(update) => {
                startObserveDateRangeTimer();
                if (selectedTab === "trace") setPrimaryTraceDateFilter(update);
                else setPrimarySpanDateFilter(update);
              }}
              skillPickerWindow={skillValueRange}
              hasActiveFilter={hasActiveFilter}
              canSaveView={
                canSaveViewDeferred ||
                Boolean(activeSavedView && !activeSavedView.can_edit)
              }
              saveViewLabel={
                activeSavedView && !activeSavedView.can_edit
                  ? "Save a copy"
                  : "Save view"
              }
              isSavingView={isUpdatingSavedView || isUpdatingWorkspaceView}
              onSaveView={handleSaveView}
              onFilterToggle={() => {
                // Clear any chip/+ anchor so the popover re-anchors to the
                // toolbar Filter button (avoids opening on a stale anchor).
                // The toolbar button always edits the PRIMARY filters, so
                // reset the target too — otherwise a prior Compare Graph
                // edit leaves filterTarget="compare" and applying from the
                // toolbar would overwrite compare filters instead.
                setFilterTarget("primary");
                setExternalFilterAnchor(null);
                setIsPrimaryFilterOpen(!isPrimaryFilterOpen);
              }}
              inputOutputSearch={inputOutputSearch}
              inputOutputSearchScope={filtersStorageKey}
              inputOutputSearchTarget={inputOutputSearchTarget}
              onInputOutputSearchChange={handleInputOutputSearchChange}
              onApplyExtraFilters={handlePanelApplyExtraFilters}
              onClearExtraFilters={handlePanelClearExtraFilters}
              graphFilters={selectPanelGraphFilters(
                filterTarget,
                extraFilters,
                compareExtraFilters,
              )}
              isFilterOpen={isPrimaryFilterOpen}
              externalFilterAnchor={externalFilterAnchor}
              filterTarget={filterTarget}
              onApplyCompareExtraFilters={applyPanelCompareExtraFilters}
              onClearCompareExtraFilters={clearCompareExtraFilters}
              filters={
                selectedTab === "trace"
                  ? primaryTraceFilters
                  : primarySpanFilters
              }
              setFilters={
                selectedTab === "trace"
                  ? setPrimaryTraceFilters
                  : setPrimarySpanFilters
              }
              filterDefinition={primaryFilterDefinition}
              filterFields={toolbarFilterFields}
              tab={selectedTab}
              defaultFilter={defaultFilterBase}
              columns={columns[columnKey]}
              onColumnVisibilityChange={(e) => {
                setColumnConfigureAnchor(e?.currentTarget || null);
                setOpenColumnConfigure(true);
              }}
              setColumns={(updatedColumns) =>
                setColumns((prev) => ({
                  ...prev,
                  [columnKey]: updatedColumns,
                }))
              }
              onAutoSize={handleAutoSize}
              autoSizeAllCols={autoSizeAllCols}
              onAddCustomColumn={() => setOpenCustomColumn(true)}
              cellHeight={cellHeight}
              setCellHeight={setCellHeight}
              viewMode={effectiveViewMode}
              onViewModeChange={setViewMode}
              hasEvalFilter={hasEvalFilter}
              onToggleEvalFilter={() => setHasEvalFilter((current) => !current)}
              showEvalToggle={
                !!columnKey &&
                columns[columnKey]?.some(
                  (col) => col?.groupBy === "Evaluation Metrics",
                )
              }
              showErrors={showErrors}
              onToggleErrors={() => setShowErrors((current) => !current)}
              showNonAnnotated={showNonAnnotated}
              onToggleNonAnnotated={() =>
                setShowNonAnnotated((current) => !current)
              }
              bookmarkedOnly={Boolean(bookmarkedOnly)}
              onToggleBookmarked={
                projectSource !== PROJECT_SOURCE.SIMULATOR
                  ? () => setBookmarkedOnly((current) => !current)
                  : undefined
              }
              groupBy={groupBy}
              onGroupByChange={handleGroupByChange}
              hiddenGroupByOptions={hiddenGroupByOptions}
              rowCount={getLiveGridRefApi(currentGridRef)?.totalRowCount}
              onCompareToggle={() => setShowCompare(!showCompare)}
              isCompareActive={showCompare}
              onResetView={handleResetView}
              onSaveAsNewView={isUserMode ? undefined : handleSaveAsNewView}
              projectId={toolbarProjectId}
              allowWorkspaceScope={isUserMode}
              agentGraphEnabled={Boolean(primaryAgentGraphProjectId)}
              bulkActions={(() => {
                if (projectSource === PROJECT_SOURCE.SIMULATOR) {
                  return withoutReplayForRestrictedOrgs(
                    gateObserveWriteActions(
                      withReplayLockedForViewers(
                        [
                          // First, and shown to every organization,
                          // environment-only ones included.
                          evidenceAction,
                          {
                            id: REPLAY_ACTION_ID,
                            label: "Replay Calls",
                            icon: "solar:play-linear",
                          },
                          {
                            id: "dataset",
                            label: "Move to dataset",
                            icon: "solar:move-to-folder-linear",
                          },
                          {
                            id: "tags",
                            label: "Add tags",
                            icon: "solar:tag-linear",
                          },
                          {
                            id: "annotation-queue",
                            label: "Add to annotation queue",
                            icon: "solar:clipboard-list-linear",
                            disabled:
                              !simCallFilterSelectionMode &&
                              (selectedCallIds?.length || 0) > 0 &&
                              (simCallMeta.unavailableSelectedCount || 0) >=
                                (selectedCallIds?.length || 0),
                            disabledReason:
                              "Selected calls are still in progress. Wait for traces to finish before adding them to an annotation queue.",
                          },
                        ],
                        canAddScenarios,
                      ),
                      canEditObserve,
                    ),
                    restrictSimulateToEnvironments,
                  );
                }
                const datasetUnavailableOnUnloadedPage =
                  selectedTab === "trace"
                    ? isTracePageSelectAll && !hasTracePageRows
                    : isSpanPageSelectAll && !hasSpanPageRows;
                const all = [
                  {
                    id: "dataset",
                    label: "Move to dataset",
                    icon: "solar:move-to-folder-linear",
                    disabled: datasetUnavailableOnUnloadedPage,
                    disabledReason: datasetUnavailableOnUnloadedPage
                      ? "Wait for rows to load, or select all matching items."
                      : undefined,
                  },
                  {
                    id: "tags",
                    label: "Add tags",
                    icon: "solar:tag-linear",
                  },
                  {
                    id: "annotation-queue",
                    label: "Add to annotation queue",
                    icon: "solar:clipboard-list-linear",
                  },
                  {
                    id: "annotate",
                    label: "Annotate",
                    icon: "solar:pen-new-square-linear",
                    requiresSingle: true,
                  },
                ];
                // Annotate requires a span — hide on trace tab. A test is
                // made from whole conversations: first on the trace tab, and
                // off on the spans tab, with the reason.
                const compareAction = {
                  id: "compare",
                  label: "Compare traces",
                  icon: "solar:columns-2-linear",
                  requiresExactCount: 2,
                  prominent: true,
                };
                // Delete is offered on the project's trace tab only, and
                // refused for a cross-page select-all (see
                // traceListDeleteActions).
                const deleteAction = traceListDeleteActions({
                  projectId: observeId,
                  pickedIds: activeSelectedTraceIds,
                  selectAll: isTraceCrossPageSelectAll,
                  selectAllCount: traceSelectionCount.count,
                  canDelete: canDeleteTraces,
                });
                return gateObserveWriteActions(
                  selectedTab === "trace"
                    ? [
                        evidenceAction,
                        compareAction,
                        ...all.filter((a) => a.id !== "annotate"),
                        ...deleteAction,
                      ]
                    : [
                        {
                          ...evidenceAction,
                          disabled: true,
                          disabledReason: HANDOFF_COPY.notSpans,
                        },
                        ...all,
                      ],
                  canEditObserve,
                );
              })()}
              selectedCount={
                projectSource === PROJECT_SOURCE.SIMULATOR
                  ? simCallFilterSelectionMode
                    ? simCallMeta.totalMatching ??
                      simCallMeta.totalPages * simCallMeta.pageLimit
                    : selectedCallIds?.length || 0
                  : selectedTab === "trace"
                    ? effectiveTraceSelectionCount.count
                    : effectiveSpanSelectionCount.count
              }
              selectedCountIsLowerBound={
                projectSource === PROJECT_SOURCE.SIMULATOR
                  ? simCallFilterSelectionMode &&
                    simCallMeta.totalMatchingIsLowerBound
                  : selectedTab === "trace"
                    ? effectiveTraceSelectionCount.isLowerBound
                    : effectiveSpanSelectionCount.isLowerBound
              }
              allMatching={
                (projectSource === PROJECT_SOURCE.SIMULATOR &&
                  simCallFilterSelectionMode) ||
                (selectedTab === "trace" && effectiveFilterSelectionMode) ||
                (selectedTab === "spans" && spanFilterSelectionMode)
              }
              onClearSelection={() => {
                if (projectSource === PROJECT_SOURCE.SIMULATOR) {
                  primaryCallLogsGridRef.current?.deselectAll?.();
                  compareCallLogsGridRef.current?.deselectAll?.();
                  setSelectedCallIds([]);
                  return;
                }
                if (selectedTab === "trace") {
                  deselectGridRef(primaryTraceGridRef);
                  if (selectedGraph === "compare") {
                    deselectGridRef(compareTraceGridRef);
                  }
                } else {
                  deselectGridRef(primarySpanGridRef);
                  if (selectedGraph === "compare") {
                    deselectGridRef(compareSpanGridRef);
                  }
                }
              }}
              onBulkAction={(actionId, event) => {
                const anchor = event?.currentTarget || null;
                const isSimulator = projectSource === PROJECT_SOURCE.SIMULATOR;
                // Voice/calls path: route only its own actions.
                if (isSimulator) {
                  if (actionId === EVIDENCE_ACTION_ID) {
                    setEvidenceAnchor(anchor);
                  } else if (actionId === "annotation-queue") {
                    setQueueAnchorEl(anchor);
                  } else if (actionId === "dataset") {
                    setOpenAddDataset(true);
                  } else if (actionId === REPLAY_ACTION_ID) {
                    // Mirror the standalone "Replay Calls" button flow
                    if (openReplaySessionDrawer[REPLAY_MODULES.TRACES]) {
                      setIsReplayDrawerCollapsed(REPLAY_MODULES.TRACES, false);
                      return;
                    }
                    createReplaySessions(
                      {
                        project_id: observeId,
                        replay_type: REPLAY_MODULES.TRACES,
                        ids: selectedCallIds,
                        select_all: false,
                      },
                      {
                        onSuccess: (data) => {
                          useSessionsGridStore
                            .getState()
                            .setToggledNodes(selectedCallIds);
                          setCreatedReplay(data?.data?.result);
                          setReplayType(REPLAY_TYPES.NEW_GROUP);
                          setOpenReplaySessionDrawer(
                            REPLAY_MODULES.TRACES,
                            true,
                          );
                        },
                        onError: () => {
                          enqueueSnackbar("Failed to start replay", {
                            variant: "error",
                          });
                        },
                      },
                    );
                  } else if (actionId === "tags") {
                    // Call rows don't carry tags — fetch current tags per
                    // trace so the popover can merge correctly. Guard
                    // against concurrent clicks triggering duplicate fetches.
                    // A call's trace id can exist in several projects, so
                    // read this project's copy.
                    if (tagsFetching) return;
                    const ids = (selectedCallIds || []).filter(Boolean);
                    if (ids.length === 0) return;
                    setTagsFetching(true);
                    Promise.all(
                      ids.map((id) =>
                        axios
                          .get(endpoints.project.getTrace(id), {
                            params: { project_id: observeId },
                          })
                          .then((res) => ({
                            id,
                            type: "trace",
                            currentTags: res?.data?.result?.trace?.tags || [],
                          })),
                      ),
                    )
                      .then((items) => {
                        setTagsBulkItems(items);
                        setTagsAnchorEl(anchor);
                      })
                      // The PATCH replaces a call's tags, so an unread call
                      // must not be seeded empty.
                      .catch(() => {
                        enqueueSnackbar("Could not load current tags", {
                          variant: "error",
                        });
                      })
                      .finally(() => setTagsFetching(false));
                  }
                  return;
                }
                if (actionId === EVIDENCE_ACTION_ID) {
                  setEvidenceAnchor(anchor);
                  return;
                }
                if (actionId === "compare") {
                  if (
                    selectedTab === "trace" &&
                    !effectiveFilterSelectionMode &&
                    activeSelectedTraceRefs.length === 2
                  ) {
                    setCompareTracesParam(
                      serializeCompareTraces(activeSelectedTraceRefs),
                    );
                  }
                  return;
                }
                if (
                  selectedTab === "trace" &&
                  bookmarkedOnly &&
                  allTracesSelected &&
                  [
                    "annotation-queue",
                    "dataset",
                    "tags",
                    "annotate",
                    "delete",
                  ].includes(actionId)
                ) {
                  enqueueSnackbar(
                    "Select specific bookmarked traces for this action",
                    { variant: "info" },
                  );
                  return;
                }
                const isCrossPageSelectAll =
                  selectedTab === "trace"
                    ? isTraceCrossPageSelectAll
                    : isSpanCrossPageSelectAll;
                if (
                  selectedTab === "spans" &&
                  activeSpanSourceSelection.error &&
                  ["dataset", "annotation-queue", "annotate"].includes(actionId)
                ) {
                  enqueueSnackbar(activeSpanSourceSelection.error.message, {
                    variant: "error",
                  });
                  return;
                }
                // Tags / annotate / delete operate on enumerated IDs. Once the
                // user opts into cross-page filter mode via SelectAllBanner
                // (or when the current page has no loaded rows), these actions
                // cannot target unloaded pages.
                if (
                  isCrossPageSelectAll &&
                  ["tags", "annotate", "delete"].includes(actionId)
                ) {
                  enqueueSnackbar(
                    "Deselect 'all' and pick specific items for this action",
                    { variant: "info" },
                  );
                  return;
                }
                // Dataset select-all resolves rows within one project; the
                // user page spans projects and has none to send.
                if (
                  isCrossPageSelectAll &&
                  isUserMode &&
                  actionId === "dataset"
                ) {
                  enqueueSnackbar(
                    "Select-all across projects can't be added to a dataset. Pick specific items.",
                    { variant: "info" },
                  );
                  return;
                }
                if (
                  actionId === "dataset" &&
                  (selectedTab === "trace"
                    ? isTracePageSelectAll && !hasTracePageRows
                    : isSpanPageSelectAll && !hasSpanPageRows)
                ) {
                  return;
                }
                switch (actionId) {
                  case "dataset":
                    setOpenAddDataset(true);
                    break;
                  case "tags": {
                    // Snapshot the selection's current tags from the grid
                    // so the popover can merge against per-item state. Under
                    // page-scoped header select-all, read only the visible
                    // page's selected rows so cached rows from other pages
                    // are not tagged.
                    const grid = getLiveGridRefApi(
                      selectedTab === "trace"
                        ? primaryTraceGridRef
                        : primarySpanGridRef,
                    );
                    const isPageSelectAll =
                      selectedTab === "trace"
                        ? isTracePageSelectAll
                        : isSpanPageSelectAll;
                    const nodes = isPageSelectAll
                      ? getCurrentPageSelectedNodes(grid, {
                          toggled:
                            selectedTab === "trace"
                              ? selectedTraces
                              : selectedSpans,
                          selectAll: true,
                        })
                      : grid?.getSelectedNodes?.() || [];
                    setTagsBulkItems(
                      nodes
                        .map((n) => ({
                          id:
                            selectedTab === "trace"
                              ? n.data?.trace_id
                              : n.data?.span_id,
                          type: selectedTab === "trace" ? "trace" : "span",
                          currentTags: n.data?.tags || [],
                        }))
                        .filter((i) => i.id),
                    );
                    setTagsAnchorEl(anchor);
                    break;
                  }
                  case "annotation-queue":
                    setQueueAnchorEl(anchor);
                    break;
                  case "annotate":
                    setOpenAnnotateDrawer(true);
                    break;
                  case "delete":
                    // The same ids the menu counted: the picked or visible
                    // page rows of the trace list, never a cross-page
                    // select-all (refused above).
                    if (
                      selectedTab === "trace" &&
                      observeId &&
                      !isTraceCrossPageSelectAll &&
                      activeSelectedTraceIds.length > 0
                    ) {
                      setDeleteTraceIds(activeSelectedTraceIds);
                      setDeleteTracesOpen(true);
                    }
                    break;
                  default:
                    break;
                }
              }}
              isSimulator={projectSource === PROJECT_SOURCE.SIMULATOR}
              isSpansView={selectedTab === "spans"}
              excludeSimulationCalls={!!excludeSimulationCalls}
              onToggleSimulationCalls={() =>
                setExcludeSimulationCalls(excludeSimulationCalls ? null : true)
              }
              onAddEvals={handleAddEvals}
              // Instant eval and Insights are per project: not in the
              // cross-project user view. Insights doesn't read spans.
              onInstantEval={observeId ? openAsk : undefined}
              onInsights={
                observeId && selectedTab !== "spans" ? openInsights : undefined
              }
              onScoreAnalytics={
                observeId && projectSource !== PROJECT_SOURCE.SIMULATOR
                  ? openScoreAnalytics
                  : undefined
              }
              bulkExport={bulkExportConfig}
            />
            {/* FilterChips moved above graph section */}
            {/* Hidden: Old secondary Trace/Spans tabs — replaced by top-level tab bar */}
            <Box sx={{ display: "none" }}>
              <Box
                sx={{
                  borderBottom: 1,
                  borderColor: "divider",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  pr: theme.spacing(2),
                }}
              >
                <Tabs
                  value={selectedTab}
                  onChange={(e, value) => {
                    resetFilters();
                    switchSelectedTab(value);
                  }}
                  aria-label="change tabs"
                  sx={{
                    boxShadow: "none",
                    "& .MuiTab-root": {
                      margin: "0 !important",
                    },
                  }}
                >
                  <Tab
                    label="Trace"
                    value="trace"
                    sx={{
                      margin: theme.spacing(0),
                    }}
                  />
                  <Tab
                    label="Spans"
                    value="spans"
                    sx={{
                      margin: theme.spacing(0),
                    }}
                  />
                </Tabs>

                <Box
                  display={"flex"}
                  gap={theme.spacing(1)}
                  alignItems={"center"}
                >
                  <Box>
                    {getLiveGridRefApi(currentGridRef) && (
                      <TotalRowsStatusBar
                        api={getLiveGridRefApi(currentGridRef)}
                      />
                    )}
                  </Box>
                  <Divider
                    orientation="vertical"
                    flexItem
                    sx={{ my: theme.spacing(1) }}
                  />{" "}
                  <Button
                    size="small"
                    sx={{
                      padding: 0,
                      width: 30,
                      margin: 0,
                      minWidth: 0,
                      "& .MuiButton-startIcon": {
                        margin: 0,
                      },
                    }}
                    ref={columnConfigureRef}
                    onClick={() => setOpenColumnConfigure(true)}
                  >
                    <SvgColor
                      src="/assets/icons/action_buttons/ic_column.svg"
                      sx={{ height: "14px", width: "14px" }}
                    />
                  </Button>
                  <Divider
                    orientation="vertical"
                    flexItem
                    sx={{ my: theme.spacing(1) }}
                  />{" "}
                  <Box
                    sx={{
                      display: "flex",
                      flexDirection: "row",
                      alignItems: "center",
                      gap: 2,
                    }}
                  >
                    <ShowComponent
                      condition={
                        !!columnKey &&
                        columns[columnKey]?.some(
                          (col) => col?.groupBy === "Evaluation Metrics",
                        )
                      }
                    >
                      <Button
                        sx={{
                          borderColor: hasEvalFilter
                            ? "action.selected"
                            : undefined,
                        }}
                        variant="outlined"
                        size="small"
                        onClick={() => setHasEvalFilter(!hasEvalFilter)}
                        startIcon={
                          <Checkbox
                            size="small"
                            checked={hasEvalFilter}
                            tabIndex={-1}
                            disableRipple
                            inputProps={{ "aria-hidden": true }}
                            sx={{ p: 0 }}
                          />
                        }
                      >
                        {`Show ${selectedTab === "trace" ? "Traces" : "Spans"} with Evals`}
                      </Button>
                    </ShowComponent>

                    <CustomTooltip
                      show={true}
                      title={
                        autoSizeAllCols
                          ? "Reset column size"
                          : "Automatically resizes all columns based on their content"
                      }
                      placement="bottom"
                      arrow
                      size="small"
                      type="black"
                      slotProps={{
                        popper: {
                          modifiers: [
                            {
                              name: "preventOverflow",
                              options: {
                                boundary: "viewport",
                              },
                            },
                          ],
                        },
                      }}
                    >
                      <Button
                        variant="outlined"
                        size="medium"
                        onClick={handleAutoSize}
                        startIcon={
                          !autoSizeAllCols ? (
                            <SvgColor
                              src="/assets/icons/ic_autosize_columns.svg"
                              width={14}
                              height={14}
                            />
                          ) : (
                            <SvgColor
                              src="/assets/icons/ic_reload.svg "
                              width={14}
                              height={14}
                            />
                          )
                        }
                      >
                        {autoSizeAllCols ? "Reset Columns" : "Autosize Columns"}
                      </Button>
                    </CustomTooltip>
                    {/* <ShowComponent condition={selectedTab === "trace"}>
                    <ReplayTraces
                      gridApi={
                        selectedGraph === "primary"
                          ? primaryTraceGridRef.current?.api
                          : compareTraceGridRef.current?.api
                      }
                    />
                  </ShowComponent> */}
                    <CustomTooltip
                      show={true}
                      title="All the data points will get added as a dataset"
                      placement="bottom"
                      arrow
                      size="small"
                      type="black"
                      slotProps={{
                        popper: {
                          modifiers: [
                            {
                              name: "preventOverflow",
                              options: {
                                boundary: "viewport",
                              },
                            },
                          ],
                        },
                      }}
                    >
                      <span>
                        <Button
                          size="small"
                          variant="contained"
                          color="primary"
                          startIcon={
                            <Iconify
                              icon="solar:add-linear"
                              width="14px"
                              height="14px"
                            />
                          }
                          onClick={() => setOpenAddDataset(true)}
                          disabled={
                            !RolePermission.DATASETS[PERMISSIONS.UPDATE][
                              role
                            ] ||
                            (selectedTab === "trace"
                              ? !(
                                  selectedTraces?.length > 0 ||
                                  allTracesSelected
                                )
                              : !(
                                  selectedSpans?.length > 0 || allSpansSelected
                                ))
                          }
                        >
                          <Typography
                            typography="s2"
                            fontWeight={"fontWeightMedium"}
                          >
                            Add to dataset
                          </Typography>
                        </Button>
                      </span>
                    </CustomTooltip>
                  </Box>
                </Box>
                <AddDataset
                  handleClose={() => {
                    setOpenAddDataset(false);
                  }}
                  actionToDataset={openAddDataset}
                  selectedTraces={(() => {
                    if (projectSource === PROJECT_SOURCE.SIMULATOR) {
                      // Simulator calls are traces under the hood
                      return (selectedCallIds || []).filter(Boolean);
                    }
                    return effectiveFilterSelectionMode
                      ? selectedTraceIds
                      : activeSelectedTraceIds;
                  })()}
                  selectedSpans={
                    spanFilterSelectionMode
                      ? spanSourceSelection.ids
                      : activeSpanSourceSelection.ids
                  }
                  currentTab={
                    projectSource === PROJECT_SOURCE.SIMULATOR
                      ? "trace"
                      : selectedTab
                  }
                  selectAll={
                    projectSource === PROJECT_SOURCE.SIMULATOR
                      ? false
                      : selectedTab === "trace"
                        ? effectiveFilterSelectionMode
                        : spanFilterSelectionMode
                  }
                  // The same filters the primary grid sends for its list
                  // fetch, so select-all adds exactly the rows it counted.
                  selectAllFilters={toBackendFilters([
                    ...(selectedTab === "trace"
                      ? primaryTraceValidatedFilters
                      : primarySpanValidatedFilters),
                    ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
                    ...(extraFilters || []),
                    ...(metricFilters || []),
                  ])}
                  // The topic the Trace grid narrows its list to.
                  selectAllTopic={listTopic}
                  onSuccess={() => {
                    if (projectSource === PROJECT_SOURCE.SIMULATOR) {
                      primaryCallLogsGridRef.current?.deselectAll?.();
                      compareCallLogsGridRef.current?.deselectAll?.();
                      setSelectedCallIds([]);
                      return;
                    }
                    if (selectedTab === "trace") {
                      deselectGridRef(primaryTraceGridRef);
                      if (selectedGraph === "compare") {
                        deselectGridRef(compareTraceGridRef);
                      }
                    } else {
                      deselectGridRef(primarySpanGridRef);
                      if (selectedGraph === "compare") {
                        deselectGridRef(compareSpanGridRef);
                      }
                    }
                  }}
                />
              </Box>
            </Box>
            {/* end hidden old toolbar */}

            {/* Bulk action dialogs (portal-mounted) */}
            <Suspense fallback={null}>
              <AddTagsPopover
                open={Boolean(tagsAnchorEl)}
                anchorEl={tagsAnchorEl}
                onClose={() => {
                  // onClose (not onSuccess) does the deselect/refresh —
                  // the popover stays open across multiple tag adds; we
                  // only want to flush selection state when the user is
                  // done and closes the popover. As after a delete, only
                  // refreshAll makes the grids forget the pages they have
                  // read, so the new tags show at once.
                  refreshAll();
                  if (projectSource === PROJECT_SOURCE.SIMULATOR) {
                    primaryCallLogsGridRef.current?.deselectAll?.();
                    compareCallLogsGridRef.current?.deselectAll?.();
                    setSelectedCallIds([]);
                  } else if (selectedTab === "trace") {
                    deselectGridRef(primaryTraceGridRef);
                  } else {
                    deselectGridRef(primarySpanGridRef);
                  }
                  setTagsAnchorEl(null);
                  setTagsBulkItems([]);
                }}
                onSuccess={() => {
                  // Saved after the popover was closed: the refresh above
                  // read the list before these tags were stored.
                  if (!tagsAnchorEl) refreshAll();
                }}
                bulkItems={tagsBulkItems}
              />
            </Suspense>
            {evidenceAnchor ? (
              <Suspense fallback={null}>
                <ObserveHandoff
                  anchorEl={evidenceAnchor}
                  onClose={() => setEvidenceAnchor(null)}
                  projectId={observeId}
                  {...(() => {
                    // Select-all travels as the grid's own filter, as the
                    // queue's filter mode sends it; its toggled rows are the
                    // ones left out.
                    const gridFilter = toBackendFilters([
                      ...primaryCombinedFilters,
                      ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
                      ...(extraFilters || []),
                      ...(metricFilters || []),
                    ]);
                    if (projectSource === PROJECT_SOURCE.SIMULATOR) {
                      if (simCallFilterSelectionMode)
                        return {
                          kind: "call",
                          selection: observeSelection(
                            "call",
                            observeId,
                            gridFilter,
                            [],
                            !!excludeSimulationCalls,
                          ),
                        };
                      return {
                        kind: "call",
                        ids: (selectedCallIds || []).filter(Boolean),
                      };
                    }
                    if (effectiveFilterSelectionMode)
                      return {
                        kind: "trace",
                        selection: observeSelection(
                          "trace",
                          observeId,
                          gridFilter,
                          selectedTraceIds,
                        ),
                      };
                    return { kind: "trace", ids: activeSelectedTraceIds };
                  })()}
                />
              </Suspense>
            ) : null}
            <Suspense fallback={null}>
              <AddToQueueDialog
                anchorEl={queueAnchorEl}
                onClose={() => setQueueAnchorEl(null)}
                sourceType={(() => {
                  // Simulator projects surface voice calls whose selected IDs
                  // come from CallLogsGrid as `row.trace_id` — send them as
                  // traces, not call_executions.
                  if (projectSource === PROJECT_SOURCE.SIMULATOR)
                    return "trace";
                  return selectedTab === "trace" ? "trace" : "observation_span";
                })()}
                sourceIds={(() => {
                  // In filter mode, `sourceIds` carries the *excluded*
                  // (deselected) IDs — the backend subtracts them from the
                  // full filter match set server-side. Simulator filter
                  // mode currently always posts an empty exclude_ids; per-row
                  // deselection after opt-in is a follow-up (client-side
                  // CallLogsGrid has no inverted-selection model).
                  if (effectiveFilterSelectionMode && selectedTab === "trace") {
                    return selectedTraceIds;
                  }
                  if (spanFilterSelectionMode && selectedTab === "spans") {
                    return spanSourceSelection.ids;
                  }
                  if (
                    simCallFilterSelectionMode &&
                    projectSource === PROJECT_SOURCE.SIMULATOR
                  ) {
                    return [];
                  }
                  if (projectSource === PROJECT_SOURCE.SIMULATOR)
                    return (selectedCallIds || []).filter(Boolean);
                  return selectedTab === "trace"
                    ? activeSelectedTraceIds
                    : activeSpanSourceSelection.ids;
                })()}
                itemName={(() => {
                  if (projectSource === PROJECT_SOURCE.SIMULATOR) return "Call";
                  return selectedTab === "trace" ? "Trace" : "Span";
                })()}
                selectionMode={(() => {
                  if (effectiveFilterSelectionMode && selectedTab === "trace")
                    return "filter";
                  if (spanFilterSelectionMode && selectedTab === "spans")
                    return "filter";
                  if (
                    simCallFilterSelectionMode &&
                    projectSource === PROJECT_SOURCE.SIMULATOR
                  )
                    return "filter";
                  return "manual";
                })()}
                filter={(() => {
                  // Mirror exactly what each grid sends for its list fetch so
                  // the backend filter-mode resolver matches the same rows
                  // the user sees. Missing any of extraFilters / metricFilters
                  // / hasEvalFilter here causes the resolver to match a wider
                  // set than the grid, leading to the bug where "N selected"
                  // under a chip/metric filter adds MORE than N to the queue.
                  if (effectiveFilterSelectionMode && selectedTab === "trace") {
                    return [
                      ...primaryCombinedFilters,
                      ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
                      ...(extraFilters || []),
                      ...(metricFilters || []),
                    ];
                  }
                  if (spanFilterSelectionMode && selectedTab === "spans") {
                    return [
                      ...primarySpanValidatedFilters,
                      ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
                      ...(extraFilters || []),
                      ...(metricFilters || []),
                    ];
                  }
                  if (
                    simCallFilterSelectionMode &&
                    projectSource === PROJECT_SOURCE.SIMULATOR
                  ) {
                    return [
                      ...primaryCombinedFilters,
                      ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
                      ...(extraFilters || []),
                      ...(metricFilters || []),
                    ];
                  }
                  return null;
                })()}
                projectId={observeId}
                isVoiceCall={projectSource === PROJECT_SOURCE.SIMULATOR}
                removeSimulationCalls={
                  projectSource === PROJECT_SOURCE.SIMULATOR
                    ? !!excludeSimulationCalls
                    : false
                }
                onSuccess={() => {
                  if (effectiveFilterSelectionMode && selectedTab === "trace") {
                    setFilterSelectionMode(false);
                    deselectGridRef(primaryTraceGridRef);
                    return;
                  }
                  if (spanFilterSelectionMode && selectedTab === "spans") {
                    setSpanFilterSelectionMode(false);
                    deselectGridRef(primarySpanGridRef);
                    return;
                  }
                  if (
                    simCallFilterSelectionMode &&
                    projectSource === PROJECT_SOURCE.SIMULATOR
                  ) {
                    setSimCallFilterSelectionMode(false);
                    primaryCallLogsGridRef.current?.deselectAll?.();
                    compareCallLogsGridRef.current?.deselectAll?.();
                    setSelectedCallIds([]);
                    return;
                  }
                  if (projectSource === PROJECT_SOURCE.SIMULATOR) {
                    primaryCallLogsGridRef.current?.deselectAll?.();
                    compareCallLogsGridRef.current?.deselectAll?.();
                    setSelectedCallIds([]);
                    return;
                  }
                  if (selectedTab === "trace") {
                    deselectGridRef(primaryTraceGridRef);
                  } else {
                    deselectGridRef(primarySpanGridRef);
                  }
                }}
              />
            </Suspense>
            <DeleteTracesDialog
              open={deleteTracesOpen}
              onClose={() => setDeleteTracesOpen(false)}
              projectId={observeId}
              traceIds={deleteTraceIds}
              onDeleted={() => {
                // Only after a delete: a refused or failed one keeps the
                // selection so it can be retried.
                setDeleteTracesOpen(false);
                // The grids keep the pages they have read; only this refresh
                // makes them forget those, so the deleted rows leave at once.
                refreshAll();
                deselectGridRef(primaryTraceGridRef);
                if (selectedGraph === "compare") {
                  deselectGridRef(compareTraceGridRef);
                }
              }}
              onOutcomeUnknown={() => {
                // The server may still be deleting: show what is left and
                // keep the selection, so what stays can be deleted again.
                setDeleteTracesOpen(false);
                refreshAll();
              }}
            />
            <Suspense fallback={null}>
              <AnnotateDrawer
                open={openAnnotateDrawer}
                onClose={() => setOpenAnnotateDrawer(false)}
                projectId={observeId}
                listSpanId={
                  selectedTab === "spans"
                    ? activeSpanSourceSelection.ids[0] || null
                    : null
                }
                voiceObserveSpanId={null}
                runName=""
                observationType={selectedTab === "trace" ? "Trace" : "Span"}
                observationName=""
                onSubmit={(data) => {
                  const spanId =
                    selectedTab === "spans"
                      ? activeSpanSourceSelection.ids[0]
                      : null;
                  if (!spanId) {
                    enqueueSnackbar("Select a single span to annotate", {
                      variant: "warning",
                    });
                    return;
                  }
                  const { notes, ...rest } = data || {};
                  addAnnotationValues({
                    observation_span_id: spanId,
                    annotation_values: Object.fromEntries(
                      Object.entries(rest).filter(([, value]) => value !== ""),
                    ),
                    notes,
                  });
                }}
              />
            </Suspense>
            <Suspense>
              <ColumnConfigureDropDown
                open={openColumnConfigure}
                onClose={() => {
                  setOpenColumnConfigure(false);
                  setColumnConfigureAnchor(null);
                }}
                anchorEl={columnConfigureAnchor}
                columns={configureColumns}
                onColumnVisibilityChange={handleColumnVisibility}
                useGrouping
                placement="right"
                setColumns={(updatedColumns) =>
                  setColumns((prev) => ({
                    ...prev,
                    [columnKey]: withoutTopicColumn(updatedColumns),
                  }))
                }
              />
            </Suspense>
            <CustomColumnDialog
              open={openCustomColumn}
              onClose={() => setOpenCustomColumn(false)}
              attributes={attributes}
              existingColumns={columns[columnKey]}
              onAddColumns={handleAddCustomColumns}
              onRemoveColumns={handleRemoveCustomColumns}
              onAttributeSearchChange={setCustomAttributeSearch}
              inventoryControlProps={inventoryControlProps}
              attributeKeyBudget={ATTRIBUTE_KEY_BUDGET}
              skillColumns={skillColumnChoices}
              skillColumnsTitle={OBSERVE_SKILL_COPY.group}
            />
            <Box sx={{ paddingTop: 2 }}>
              <SelectAllBanner
                visible={
                  selectedTab === "trace" &&
                  traceListProjectReady &&
                  isTracePageSelectAll &&
                  effectiveTraceSelectionCount.count > 0
                }
                visibleCount={tracePageSelectedRowIds.length}
                pageRowCount={tracePage.pageRowCount}
                hasMore={tracePage.hasMore}
                totalMatching={
                  traceTotalIsLowerBound
                    ? traceTotalLowerBound || 0
                    : totalTraces || 0
                }
                totalMatchingIsLowerBound={traceTotalIsLowerBound}
                noun="trace"
                onSelectAll={() => setFilterSelectionMode(true)}
              />
              <Box
                sx={traceListBoxSx(
                  selectedTab === "trace" && selectedGraph === "primary",
                )}
              >
                <Suspense fallback={<ComponentLoader />}>
                  <TraceGrid
                    columns={columns["primary-trace"]}
                    setColumns={(columns) =>
                      setSpecificColumns("primary-trace", columns)
                    }
                    filters={primaryTraceValidatedFilters}
                    runtimeLatencySort={runtimeLatencySort}
                    extraFilters={extraFilters}
                    ref={primaryTraceGridRef}
                    onEditCustomColumns={() => setOpenCustomColumn(true)}
                    setFilters={setPrimaryTraceFilters}
                    setExtraFilters={setExtraFilters}
                    setFilterOpen={setIsPrimaryFilterOpen}
                    setLoading={setLoadingEnhanced}
                    compareType="primary"
                    hideDetailDrawer={selectedGraph !== "primary"}
                    projectId={observeId}
                    hasEvalFilter={hasEvalFilter}
                    cellHeight={cellHeight}
                    metricFilters={metricFilters}
                    pendingCustomColumnsRef={primaryTracePendingRef}
                    canonicalOrderRef={canonicalTraceOrderRef}
                    canonicalColumnsRef={canonicalTraceColumnsRef}
                    showErrors={showErrors}
                    bookmarkedOnly={Boolean(bookmarkedOnly)}
                    enabled={
                      traceListRequestReady &&
                      selectedTab === "trace" &&
                      selectedGraph === "primary"
                    }
                    sourceConfirmed={traceListProjectReady}
                    onSkillLinksExist={handleSkillLinksExist}
                    displayTemplate={displayTemplate}
                    topicColumn={traceTopicColumn}
                  />
                </Suspense>
              </Box>
              <Box
                sx={traceListBoxSx(
                  selectedTab === "trace" && selectedGraph === "compare",
                )}
              >
                <Suspense fallback={<ComponentLoader />}>
                  <TraceGrid
                    columns={columns["compare-trace"]}
                    setColumns={(columns) =>
                      setSpecificColumns("compare-trace", columns)
                    }
                    filters={compareTraceValidatedFilters}
                    extraFilters={compareExtraFilters}
                    ref={compareTraceGridRef}
                    setFilters={setCompareTraceFilters}
                    onEditCustomColumns={() => setOpenCustomColumn(true)}
                    setExtraFilters={setCompareExtraFilters}
                    setFilterOpen={setIsPrimaryFilterOpen}
                    setLoading={setLoadingEnhanced}
                    compareType="compare"
                    hideDetailDrawer={selectedGraph !== "compare"}
                    hasEvalFilter={hasEvalFilter}
                    cellHeight={cellHeight}
                    metricFilters={metricFilters}
                    pendingCustomColumnsRef={compareTracePendingRef}
                    canonicalOrderRef={canonicalTraceOrderRef}
                    canonicalColumnsRef={canonicalTraceColumnsRef}
                    projectId={observeId}
                    showErrors={showErrors}
                    bookmarkedOnly={Boolean(bookmarkedOnly)}
                    enabled={
                      traceListRequestReady &&
                      selectedTab === "trace" &&
                      selectedGraph === "compare"
                    }
                    sourceConfirmed={traceListProjectReady}
                  />
                </Suspense>
              </Box>
              <Box
                sx={{
                  display:
                    selectedTab === "spans" && traceListProjectReady
                      ? "block"
                      : "none",
                }}
              >
                <SelectAllBanner
                  visible={
                    selectedTab === "spans" &&
                    traceListProjectReady &&
                    !filterBookmarkedSpans &&
                    isSpanPageSelectAll &&
                    effectiveSpanSelectionCount.count > 0
                  }
                  visibleCount={spanPageSelectedRowIds.length}
                  pageRowCount={spanPage.pageRowCount}
                  hasMore={spanPage.hasMore}
                  totalMatching={
                    spanTotalIsLowerBound
                      ? spanTotalLowerBound || 0
                      : totalSpans || 0
                  }
                  totalMatchingIsLowerBound={spanTotalIsLowerBound}
                  noun="span"
                  onSelectAll={() => setSpanFilterSelectionMode(true)}
                />
              </Box>
              <Box
                sx={traceListBoxSx(
                  selectedTab === "spans" && selectedGraph === "primary",
                )}
              >
                <Suspense fallback={<ComponentLoader />}>
                  <SpanGrid
                    columns={columns["primary-spans"]}
                    setColumns={(columns) =>
                      setSpecificColumns("primary-spans", columns)
                    }
                    filters={primarySpanValidatedFilters}
                    extraFilters={extraFilters}
                    ref={primarySpanGridRef}
                    onEditCustomColumns={() => setOpenCustomColumn(true)}
                    hasEvalFilter={hasEvalFilter}
                    cellHeight={cellHeight}
                    metricFilters={metricFilters}
                    pendingCustomColumnsRef={primarySpansPendingRef}
                    canonicalOrderRef={canonicalSpanOrderRef}
                    canonicalColumnsRef={canonicalSpanColumnsRef}
                    setFilters={setPrimarySpanFilters}
                    setExtraFilters={setExtraFilters}
                    setFilterOpen={setIsPrimaryFilterOpen}
                    setLoading={setLoadingEnhanced}
                    compareType="primary"
                    hideDetailDrawer={selectedGraph !== "primary"}
                    enabled={
                      traceListRequestReady &&
                      selectedTab === "spans" &&
                      selectedGraph === "primary"
                    }
                    sourceConfirmed={traceListProjectReady}
                  />
                </Suspense>
              </Box>
              <Box
                sx={traceListBoxSx(
                  selectedTab === "spans" && selectedGraph === "compare",
                )}
              >
                <Suspense fallback={<ComponentLoader />}>
                  <SpanGrid
                    columns={columns["compare-spans"]}
                    setColumns={(columns) =>
                      setSpecificColumns("compare-spans", columns)
                    }
                    hasEvalFilter={hasEvalFilter}
                    cellHeight={cellHeight}
                    metricFilters={metricFilters}
                    pendingCustomColumnsRef={compareSpansPendingRef}
                    canonicalOrderRef={canonicalSpanOrderRef}
                    canonicalColumnsRef={canonicalSpanColumnsRef}
                    filters={compareSpansValidatedFilters}
                    extraFilters={compareExtraFilters}
                    ref={compareSpanGridRef}
                    onEditCustomColumns={() => setOpenCustomColumn(true)}
                    setFilters={setCompareSpansFilters}
                    setExtraFilters={setCompareExtraFilters}
                    setFilterOpen={setIsPrimaryFilterOpen}
                    setLoading={setLoadingEnhanced}
                    compareType="compare"
                    hideDetailDrawer={selectedGraph !== "compare"}
                    enabled={
                      traceListRequestReady &&
                      selectedTab === "spans" &&
                      selectedGraph === "compare"
                    }
                    sourceConfirmed={traceListProjectReady}
                  />
                </Suspense>
              </Box>
            </Box>
          </>
          <Box
            sx={{
              display:
                voiceSourceConfirmed && selectedGraph === "primary"
                  ? "block"
                  : "none",
            }}
          >
            <SelectAllBanner
              visible={
                projectSource === PROJECT_SOURCE.SIMULATOR &&
                simCallMeta.isAllOnPageSelected &&
                simCallMeta.totalPages > 1 &&
                !simCallFilterSelectionMode
              }
              visibleCount={simCallMeta.currentPageSize}
              totalMatching={
                // Prefer the backend's exact count; fall back to the
                // paged upper bound only if the API hasn't reported it
                // yet (avoids "Select all 50" when 29 match).
                simCallMeta.totalMatching ??
                simCallMeta.totalPages * simCallMeta.pageLimit
              }
              noun="call"
              totalMatchingIsLowerBound={simCallMeta.totalMatchingIsLowerBound}
              onSelectAll={() => setSimCallFilterSelectionMode(true)}
            />
            {voiceCallGridsMounted && (
              <Suspense fallback={<ComponentLoader />}>
                <CallLogsGrid
                  ref={primaryCallLogsGridRef}
                  module="project"
                  id={observeId}
                  enabled={voiceSourceConfirmed && selectedGraph === "primary"}
                  cellHeight={cellHeight}
                  setExtraFilters={setExtraFilters}
                  columnVisibility={columns["primary-trace"]}
                  onColumnsChange={(next) =>
                    setColumns((prev) => ({ ...prev, "primary-trace": next }))
                  }
                  showErrors={showErrors}
                  params={{
                    project_id: observeId,
                    remove_simulation_calls: excludeSimulationCalls,
                    filters: JSON.stringify(
                      toBackendFilters([
                        ...primaryCombinedFilters,
                        ...(extraFilters || []),
                        ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
                        ...(metricFilters || []),
                      ]),
                    ),
                    ...(voiceTopic && { topic: voiceTopic }),
                  }}
                  onRowClicked={handleRowClicked}
                  onConfigLoaded={handleSimulatorConfigLoaded}
                  onSelectionChanged={(ids) => setSelectedCallIds(ids)}
                  onSelectionMeta={setSimCallMeta}
                  onPageLoaded={voiceTopic ? handleVoicePage : undefined}
                />
              </Suspense>
            )}
          </Box>
          <Box
            sx={{
              display:
                voiceSourceConfirmed && selectedGraph === "compare"
                  ? "block"
                  : "none",
            }}
          >
            {voiceCallGridsMounted && (
              <Suspense fallback={<ComponentLoader />}>
                <CallLogsGrid
                  ref={compareCallLogsGridRef}
                  module="project"
                  id={observeId}
                  enabled={voiceSourceConfirmed && selectedGraph === "compare"}
                  setExtraFilters={setCompareExtraFilters}
                  cellHeight={cellHeight}
                  columnVisibility={columns["compare-trace"]}
                  onColumnsChange={(next) =>
                    setColumns((prev) => ({ ...prev, "compare-trace": next }))
                  }
                  showErrors={showErrors}
                  hideDrawer
                  params={{
                    project_id: observeId,
                    remove_simulation_calls: excludeSimulationCalls,
                    filters: JSON.stringify(
                      toBackendFilters([
                        ...compareCombinedFilters,
                        ...(compareExtraFilters || []),
                        ...(hasEvalFilter ? [FILTER_FOR_HAS_EVAL] : []),
                        ...(metricFilters || []),
                      ]),
                    ),
                    ...(voiceTopic && { topic: voiceTopic }),
                  }}
                  onRowClicked={handleRowClicked}
                  onConfigLoaded={handleSimulatorConfigLoaded}
                  renderDrawer={false}
                />
              </Suspense>
            )}
          </Box>
        </Box>
      </Box>
      <TraceCompareDrawer
        open={isTraceCompareOpen}
        traces={compareTraces}
        projectId={observeId}
        onClose={() => removeCompareTracesParam()}
        onSwap={() => {
          if (compareTraces.length === 2) {
            setCompareTracesParam(
              serializeCompareTraces([compareTraces[1], compareTraces[0]]),
            );
          }
        }}
      />
      {/* Old LLMFiltersDrawer removed — replaced by FilterPanel in ObserveToolbar */}
    </Box>
  );
};

LLMTracingView.propTypes = {
  mode: PropTypes.oneOf(["project", "user"]),
  userIdForUserMode: PropTypes.string,
};

export default LLMTracingView;
