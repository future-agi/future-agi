/* eslint-disable react/prop-types */
import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  Tooltip,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import { formatDistanceToNow, parseISO } from "date-fns";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import "src/styles/clean-data-table.css";
import PropTypes from "prop-types";
import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import useFitHeight from "src/hooks/use-fit-height";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { readQuery, endpoints } from "src/utils/axios";
import NumberQuickFilterPopover from "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover";
import ErrorState from "src/components/error-state";
import NoRowsOverlay from "src/sections/project-detail/CompareDrawer/NoRowsOverlay";
import {
  applyQuickFilters,
  TRACE_DEFAULT_COLUMNS,
  getTraceListColumnDefs,
  generateAnnotationColumnsForTracing,
  normalizeConfigKeys,
} from "./common";
import { RENDERER_CONFIG } from "./Renderers/common";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { userTraceRowHeightMapping } from "../UsersView/common";
import { statusBar } from "src/components/run-insights/traces-tab/common";
import { LazyTraceDetailDrawer } from "./lazyDetailDrawers";
import { useLLMTracingStoreShallow, useTraceGridStore } from "./states";
import { APP_CONSTANTS } from "src/utils/constants";
import { useReplaySessionsStoreShallow } from "../SessionsView/ReplaySessions/store";
import { REPLAY_MODULES } from "../SessionsView/ReplaySessions/configurations";
import { useShallowToggleAnnotationsStore } from "../../agents/store";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  failServerSideGridRead,
  getQueryReadState,
  QUERY_FAILED_RETRY_MESSAGE,
} from "src/utils/queryReadState";
import {
  createListCursorPagination,
  isListCursorContinuationLimitError,
  loadExactListPage,
  retryServerSideCursorLoad,
  resumePendingListPage,
  shareInFlightListPage,
} from "src/utils/listCursorPagination";
import ListCursorContinuationNotice from "./ListCursorContinuationNotice";
import { createFirstPageTelemetryReporter } from "./firstPageTelemetry";
import { trackEvent } from "src/utils/Mixpanel";
import { isServiceUnavailableError } from "./listAutoRefreshBackoff";
import { getListReadMessage, getListTotalState } from "./listTotalMetadata";
import {
  ATTRIBUTE_KEY_BUDGET_MESSAGE,
  getTraceAttributeRequestKey,
  getTraceAttributeRequestParamsFromKey,
  isAttributeKeyBudgetError,
} from "./traceAttributeRequest";
import {
  parseAxiosResult,
  parseTraceObserveListResponse,
} from "src/api/project/observe-contracts";
import {
  getCanonicalColumnSnapshot,
  mergeColumnsWithAuthoritativeConfig,
} from "./defaultColumns";
import {
  OBSERVE_GRID_MAX_BLOCKS_IN_CACHE,
  OBSERVE_GRID_MAX_CONCURRENT_REQUESTS,
} from "src/config/runtime_limits";
import {
  boundObserveListRow,
  compactObserveListResponse,
} from "./observeListPayload";
import { isExpectedRequestCancellation } from "src/utils/cacheUtils";
import { isGridApiLive, withLiveGridApi } from "src/utils/gridApi";
import CursorGridPagination from "./CursorGridPagination";
import useCursorGridPagination from "./useCursorGridPagination";
import { getTraceGridRowId } from "./traceGridRowId";
import { supportsUsageSort, USAGE_SORT_COLUMNS } from "./usageSort";
import useImmediateGridQueryTransition from "./useImmediateGridQueryTransition";
import { endObserveListTimers } from "./observeActionTimers";
import useSourceConfirmationHold from "./sourceConfirmationHold";
import {
  canRunPassiveListRefresh,
  dispatchObservePageChanged,
  FOCUS_LIST_REFRESH_MIN_GAP_MS,
  markPassiveListRefresh,
  OBSERVE_LIST_REFRESH_EVENT,
} from "../observeEvents";
import { getRandomId } from "src/utils/utils";
import {
  formatTraceTimestampParts,
  getDisplayTimeZone,
} from "src/utils/format-time";
import { formatLatency } from "./formatters";
import useObserveListScope from "./useObserveListScope";
import SkillFilterPausedState from "./SkillFilterPausedState";
import { scoredLabelId, withScoredColumnsInView } from "./scoreFilter";
import { TraceTemplateCell } from "./TraceCustomDisplaySection";
import { SKILLS_COLUMN_ID, SKILL_AGENT_COLUMN_ID } from "./defaultColumns";
import {
  setTopicFilterMeta,
  topicParamOf,
} from "src/sections/topics/explore/topicFilterStore";
import {
  loadPageTopics,
  topicColumnDef,
} from "src/sections/topics/explore/observe/topicColumnDef";
import {
  skillsColumnDef,
  SkillAgentCell,
  TracePageSkillsProbe,
} from "./Renderers/SkillsCell";
import {
  TRACE_BOOKMARK_COLUMN,
  TRACE_BOOKMARK_COLUMN_ID,
} from "./Renderers/bookmarkColumn";
import TraceBookmarkButton from "src/components/traceDetail/TraceBookmarkButton";

const AgentPanel = React.lazy(
  () => import("src/sections/skills/runtime/AgentPanel"),
);

export const TRACE_CARD_ROW_HEIGHT = 108;

function resolveCardStatusColor(status) {
  const normalized = String(status || "").toLowerCase();
  if (normalized === "error" || normalized === "failed") return "error.main";
  if (normalized === "ok" || normalized === "success") return "success.main";
  return "text.secondary";
}

function formatCardTimestamp(value) {
  if (!value) return null;
  try {
    const date = typeof value === "string" ? parseISO(value) : new Date(value);
    if (Number.isNaN(date.getTime())) return null;
    const { day, clock } = formatTraceTimestampParts(
      date,
      getDisplayTimeZone(),
    );
    return {
      iso: typeof value === "string" ? value : date.toISOString(),
      relative: formatDistanceToNow(date, { addSuffix: true }),
      full: `${day} ${clock}`,
    };
  } catch {
    return null;
  }
}

const TracePhoneCard = React.memo(function TracePhoneCard({
  data,
  node,
  api,
  context,
  openTrace,
  onSelectionChanged,
}) {
  const [selected, setSelected] = useState(() => Boolean(node?.isSelected?.()));

  useEffect(() => {
    setSelected(Boolean(node?.isSelected?.()));
    if (!node?.addEventListener) return undefined;
    const syncSelection = () => setSelected(Boolean(node.isSelected?.()));
    node.addEventListener("rowSelected", syncSelection);
    return () => node.removeEventListener?.("rowSelected", syncSelection);
  }, [node]);

  if (!data) return null;

  const traceName =
    data.trace_name || data.operation_name || data.trace_id || "Untitled trace";
  const statusLabel = data.status || "-";
  const statusColor = resolveCardStatusColor(data.status);
  const stamp = formatCardTimestamp(data.start_time);
  const canBookmark = context?.canBookmark !== false;

  const handleOpen = () => {
    if (typeof openTrace === "function") {
      openTrace(data);
    }
  };

  const handleSelectToggle = (event) => {
    event.stopPropagation();
    const next = !selected;
    setSelected(next);
    node?.setSelected?.(next);
    if (typeof onSelectionChanged === "function") {
      onSelectionChanged({ api });
    }
  };

  return (
    <Box
      data-testid="trace-card"
      onClick={handleOpen}
      sx={{
        width: "100%",
        maxWidth: "100%",
        minWidth: 0,
        height: "100%",
        overflow: "hidden",
        boxSizing: "border-box",
        display: "flex",
        flexDirection: "column",
        justifyContent: "space-between",
        px: 1.5,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        cursor: "pointer",
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 1,
          minWidth: 0,
          width: "100%",
        }}
      >
        <Checkbox
          size="small"
          checked={selected}
          onClick={(event) => event.stopPropagation()}
          onChange={handleSelectToggle}
          inputProps={{ "aria-label": `Select trace ${traceName}` }}
          sx={{ p: 0.25, mt: -0.25, flexShrink: 0 }}
        />
        <ButtonBase
          type="button"
          onClick={(event) => {
            event.stopPropagation();
            handleOpen();
          }}
          sx={{
            flex: 1,
            minWidth: 0,
            textAlign: "left",
            justifyContent: "flex-start",
            alignItems: "flex-start",
            borderRadius: 0.5,
          }}
        >
          <Box
            component="span"
            sx={{
              fontSize: 12,
              fontWeight: 500,
              lineHeight: 1.35,
              color: "text.primary",
              overflowWrap: "anywhere",
              whiteSpace: "normal",
              display: "-webkit-box",
              WebkitBoxOrient: "vertical",
              WebkitLineClamp: 2,
              overflow: "hidden",
            }}
          >
            {traceName}
          </Box>
        </ButtonBase>
        <Box
          data-testid="trace-card-status"
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            flexShrink: 0,
            whiteSpace: "nowrap",
            fontSize: 11,
            fontWeight: 500,
            color: statusColor,
          }}
        >
          <Box
            component="span"
            aria-hidden="true"
            sx={{
              width: 6,
              height: 6,
              borderRadius: "50%",
              bgcolor: "currentColor",
              flexShrink: 0,
            }}
          />
          {statusLabel}
        </Box>
        <TraceBookmarkButton
          traceId={data.trace_id}
          projectId={data.project_id || context?.projectId || undefined}
          bookmarked={data.bookmarked === true}
          disabled={!canBookmark}
          onChange={(bookmarked) => {
            const row = node?.data || data;
            if (!row || typeof node?.setData !== "function") return;
            // The row itself, not a copy: the kept page holds this object.
            row.bookmarked = bookmarked;
            node.setData(row);
          }}
          iconSize={14}
          sx={{ p: 0.25, flexShrink: 0 }}
        />
      </Box>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
          minWidth: 0,
          pl: 3.5,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1.25,
            minWidth: 0,
            overflow: "hidden",
            color: "text.secondary",
            fontSize: 11,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {data.latency != null && (
            <Typography
              component="span"
              variant="caption"
              color="text.secondary"
            >
              {formatLatency(data.latency)}
            </Typography>
          )}
          {data.total_tokens != null && (
            <Typography
              component="span"
              variant="caption"
              color="text.secondary"
            >
              {`${data.total_tokens} total`}
            </Typography>
          )}
          {data.cost != null && (
            <Typography
              component="span"
              variant="caption"
              color="text.secondary"
            >
              {`$${data.cost}`}
            </Typography>
          )}
        </Box>
        {stamp && (
          <Tooltip title={stamp.full} arrow placement="top">
            <Typography
              component="time"
              dateTime={stamp.iso}
              tabIndex={0}
              variant="caption"
              color="text.secondary"
              onClick={(event) => event.stopPropagation()}
              sx={{
                flexShrink: 0,
                whiteSpace: "nowrap",
              }}
            >
              {stamp.relative}
            </Typography>
          </Tooltip>
        )}
      </Box>
    </Box>
  );
});

const traceRowIdentity = (row) => {
  const id = row?.trace_id || row?.id;
  return id ? `${row?.project_id || ""}:${id}` : null;
};
// Leave room for the row checkbox and let the trace name take the spare width.
const PHONE_COLUMN_SIZES = new Map([
  ["trace_name", { minWidth: 112, flex: 2 }],
  ["operation_name", { minWidth: 112, flex: 2 }],
  ["status", { minWidth: 84, maxWidth: 104, flex: 1 }],
  ["latency", { minWidth: 72, maxWidth: 88, flex: 1 }],
]);
const EMPTY_EXTRA_FILTERS = [];
// Creation order of trace-list datasources, so a replaced one can be told
// apart from its replacement (see liveDataSourceRef).
const DATA_SOURCE_SEQUENCE = new WeakMap();
let dataSourceSequence = 0;
const IDLE_TRACE_SKILLS = Object.freeze({ status: "idle", byTrace: {} });
const readTracePage = (params, signal) =>
  readQuery(endpoints.project.getTracesForObserveProject(), { params, signal });
const TRACE_PAGE_REPEAT_AFTER_MS = 500;
const loadTraceObservePage = (params, signal) =>
  readTracePage(params, signal)
    .catch(async (error) => {
      // A busy server refuses a page (503) that it gives a moment later: ask
      // once more before the list says that it could not be read.
      if (!isServiceUnavailableError(error)) throw error;
      await new Promise((resolve) => {
        setTimeout(resolve, TRACE_PAGE_REPEAT_AFTER_MS);
      });
      if (signal?.aborted) throw error;
      return readTracePage(params, signal);
    })
    .then((response) => {
      // A list narrowed to a topic: the server names the topic back beside
      // the typed page, for the bar above the list.
      if (params.topic)
        setTopicFilterMeta("traces", response?.data?.result?.metadata);
      return parseAxiosResult(response, parseTraceObserveListResponse);
    });

const TraceGrid = React.forwardRef(
  (
    {
      filters,
      extraFilters,
      columns,
      setColumns,
      setFilters,
      setExtraFilters,
      setFilterOpen,
      setLoading,
      projectId,
      cellHeight,
      hasEvalFilter,
      metricFilters,
      runtimeLatencySort,
      pendingCustomColumnsRef,
      canonicalOrderRef,
      canonicalColumnsRef,
      // The parent's switch; the list also stays off while it is paused for a
      // skill filter (see useObserveListScope).
      enabled: parentEnabled = true,
      // False while the list runs on a remembered project source that project
      // detail has not confirmed yet: responses are held until it is.
      sourceConfirmed = true,
      showErrors = false,
      bookmarkedOnly = false,
      displayTemplate = null,
      compareType,
      // Only the visible grid of a primary/compare pair renders the drawer.
      hideDetailDrawer = false,
      // Called with the list response's skill-load probe for the first page
      // (SKILL-TRACES §7.1: the Skills column is shown by default only when
      // the project has loads in the window).
      onSkillLinksExist,
      // useObserveTopicColumn's answer: whether and how to show the Topic
      // column (Insights › Topics).
      topicColumn = null,
      onEditCustomColumns,
    },
    gridRef,
  ) => {
    const theme = useTheme();
    // The Topic column, after the server's columns where Topics is live; a
    // page's rows are looked up together, through a ref so the datasource
    // is not rebuilt when it turns on.
    const topicColumnRef = useRef(null);
    useEffect(() => {
      topicColumnRef.current = projectId ? topicColumn : null;
    }, [topicColumn, projectId]);
    const {
      enabled: topicEnabled,
      visible: topicVisible,
      unit: topicUnit,
      lenses: topicLenses,
      filterLens: topicFilterLens,
    } = topicColumn || {};
    const topicDef = useMemo(
      () =>
        topicColumnDef(
          {
            enabled: topicEnabled,
            visible: topicVisible,
            unit: topicUnit,
            lenses: topicLenses,
            filterLens: topicFilterLens,
          },
          { projectId, list: "traces" },
        ),
      [
        topicEnabled,
        topicVisible,
        topicUnit,
        topicLenses,
        topicFilterLens,
        projectId,
      ],
    );
    const isPhone = useMediaQuery(theme.breakpoints.down("sm"));
    const [phoneCardsEnabled, setPhoneCardsEnabled] = useState(true);
    const [loadedRowCount, setLoadedRowCount] = useState(0);
    const showPhoneCards = isPhone && phoneCardsEnabled;
    const gridThemeParams = useMemo(
      () => ({
        columnBorder: false,
        headerColumnBorder: false,
        wrapperBorder: { width: 0 },
        wrapperBorderRadius: 0,
        rowBorder: { width: 1, color: theme.palette.border.subtle },
        headerFontSize: "13px",
        headerFontWeight: 500,
        headerBackgroundColor: "transparent",
        headerTextColor: theme.palette.text.primary,
        rowHoverColor: theme.palette.action.hover,
      }),
      [theme.palette.text.primary],
    );
    const agTheme = useAgThemeWith(gridThemeParams);
    const [dateInterval] = useUrlState("dateInterval", "day");
    const [, setEvalFocus, removeEvalFocus] = useUrlState("evalFocus", false);
    const { openReplaySessionDrawer, currentStep, validatedSteps } =
      useReplaySessionsStoreShallow((state) => ({
        openReplaySessionDrawer: state.openReplaySessionDrawer,
        currentStep: state.currentStep,
        validatedSteps: state.validatedSteps,
      }));

    const {
      traceDetailDrawerOpen,
      setTraceDetailDrawerOpen,
      setVisibleTraces,
    } = useLLMTracingStoreShallow((state) => ({
      traceDetailDrawerOpen: state.traceDetailDrawerOpen,
      setTraceDetailDrawerOpen: state.setTraceDetailDrawerOpen,
      setVisibleTraces: state.setVisibleTraces,
    }));
    const activeTraceId = traceDetailDrawerOpen?.traceId || null;
    const activeTraceProjectId = traceDetailDrawerOpen?.projectId || null;
    // Mount the detail drawer the first time a trace opens, then keep it
    // mounted as before so its state survives closing it.
    const [detailDrawerMounted, setDetailDrawerMounted] = useState(
      Boolean(traceDetailDrawerOpen),
    );
    if (traceDetailDrawerOpen && !detailDrawerMounted) {
      setDetailDrawerMounted(true);
    }
    const [openQuickFilter, setOpenQuickFilter] = useState(null);
    const [selectedAll, setSelectedAll] = useState(false);
    const [usageSort, setUsageSort] = useState([]);
    // Skill traces (SKILL-TRACES §7.1, lane ST9): the Skills column reads the
    // loads of the traces on the shown page in one bounded request.
    const listScope = useObserveListScope({
      filters,
      extraFilters,
      metricFilters,
      hasEvalFilter,
    });
    const { skillTracesEnabled } = listScope;
    const enabled = parentEnabled && !listScope.blocked;
    const [pageTraceIds, setPageTraceIds] = useState([]);
    // The list's probe for skill loads in the window: true, false, or null
    // while unknown (an older server, or a contract without the field). The
    // Skills column is hidden while the probe says there are none (§10 ST9).
    const [skillLinksExist, setSkillLinksExist] = useState(null);
    const [openAgent, setOpenAgent] = useState(null);
    // The agent panel is a skill-traces screen: it unmounts as soon as they
    // turn off, and its agent is forgotten so it does not reopen by itself
    // when they turn back on.
    const shownAgent = skillTracesEnabled ? openAgent : null;
    useEffect(() => {
      if (openAgent && !skillTracesEnabled) setOpenAgent(null);
    }, [openAgent, skillTracesEnabled]);
    const needsSkillHydration =
      skillTracesEnabled &&
      skillLinksExist !== false &&
      (columns || []).some(
        (column) =>
          [SKILLS_COLUMN_ID, SKILL_AGENT_COLUMN_ID].includes(column?.id) &&
          column?.isVisible !== false,
      );
    const [traceSkillsState, setTraceSkillsState] = useState(null);
    const traceSkills =
      needsSkillHydration && traceSkillsState
        ? traceSkillsState
        : IDLE_TRACE_SKILLS;
    const syncShownTraceIdsRef = useRef(null);
    const onSkillLinksExistRef = useRef(onSkillLinksExist);
    onSkillLinksExistRef.current = onSkillLinksExist;
    // The Skills column reads the traces AG Grid is showing (rendered rows of
    // the current page), not the last block it loaded: going back to a cached
    // page must not leave its cells blank.
    const syncShownTraceIds = useCallback(
      (api) => {
        if (!needsSkillHydration || !isGridApiLive(api)) return;
        const first = api.getFirstDisplayedRowIndex?.();
        const last = api.getLastDisplayedRowIndex?.();
        if (
          !Number.isInteger(first) ||
          !Number.isInteger(last) ||
          last < first
        ) {
          return;
        }
        const ids = [];
        for (let index = first; index <= last; index += 1) {
          const id = api.getDisplayedRowAtIndex?.(index)?.data?.trace_id;
          if (id) ids.push(id);
        }
        setPageTraceIds((previous) =>
          previous.length === ids.length &&
          previous.every((id, index) => id === ids[index])
            ? previous
            : ids,
        );
      },
      [needsSkillHydration],
    );
    syncShownTraceIdsRef.current = syncShownTraceIds;
    useEffect(() => {
      if (needsSkillHydration) syncShownTraceIds(gridRef?.current?.api);
    }, [gridRef, needsSkillHydration, syncShownTraceIds]);
    const hasCostFilter = listScope.backendFilters.some((item) => {
      const config = item.filter_config || item.filterConfig || {};
      return (
        (item.column_id || item.columnId) === "cost" &&
        ["NORMAL", "SYSTEM_METRIC"].includes(
          config.col_type || config.colType || "NORMAL",
        )
      );
    });
    const canUsageSort = supportsUsageSort(projectId, listScope.backendFilters);
    const listSortKey = JSON.stringify(
      runtimeLatencySort ? [runtimeLatencySort] : canUsageSort ? usageSort : [],
    );
    useEffect(() => {
      if (!canUsageSort && usageSort.length) {
        setUsageSort([]);
        withLiveGridApi(gridRef?.current?.api, (api) =>
          api.applyColumnState({ defaultState: { sort: null } }),
        );
      }
    }, [canUsageSort, usageSort, gridRef]);
    const [readMessage, setReadMessage] = useState(null);
    const [readErrorIsBudget, setReadErrorIsBudget] = useState(false);
    const readMessageRef = useRef(null);
    const [continuationNotice, setContinuationNotice] = useState(null);
    const [gridLoading, setGridLoading] = useState(enabled);
    const [emptySourceId, setEmptySourceId] = useState(null);
    const firstPageRequestRef = useRef(0);
    const datasourceBuildCountRef = useRef(0);
    const firstPageTelemetryRef = useRef(null);
    if (!firstPageTelemetryRef.current) {
      firstPageTelemetryRef.current = createFirstPageTelemetryReporter(trackEvent);
    }
    const loadingRequestRef = useRef(0);
    const preserveRowsDuringNextRefreshRef = useRef(false);
    const gridElementRef = useRef(null);
    /* Fill to the bottom of the window from wherever the grid starts. */
    const fitHeight = useFitHeight(gridElementRef);
    const {
      beginPageLoad,
      endUnknown,
      frontierPage,
      hasMore,
      page,
      pageSize,
      provenNext,
      changePageSize,
      finishPageLoad,
      goToPage,
      isPageLoading,
      publishPage,
      resetPagination,
    } = useCursorGridPagination(gridRef, gridElementRef);

    // Use ref to track latest columns for comparison without triggering dataSource recreation
    const columnsRef = useRef(columns);
    const authoritativeConfigProjectRef = useRef(null);
    useEffect(() => {
      columnsRef.current = columns;
    }, [columns]);
    const requestedAttributeKeysKey = useMemo(
      () => getTraceAttributeRequestKey(columns),
      [columns],
    );

    const inFlightPageLoads = useRef(new Map());
    const cursorPagination = useRef(createListCursorPagination());
    // Read through refs only: confirming the source must not rebuild the
    // datasource, which would send the list request again.
    const { waitForSourceConfirmation, releaseHeldRequests, hasHeldRequests } =
      useSourceConfirmationHold(sourceConfirmed);
    // Gate the boundary on whether its cursor is still remembered — reset(),
    // an LRU eviction, or a filter/date/page-size change can all make a page
    // that was genuinely visited unreachable again. `frontierPage` is
    // 1-indexed (matches the UI); `canReachPage` takes the same 0-indexed
    // convention as `requestParams`.
    const furthestPage = cursorPagination.current.canReachPage(frontierPage - 1)
      ? frontierPage
      : 0;
    const { showMetricsIds, reset: resetMetricIds } =
      useShallowToggleAnnotationsStore((state) => ({
        showMetricsIds: state.showMetricsIds,
        reset: state.reset,
      }));
    const refreshGrid = useCallback(
      (purge = true) => {
        inFlightPageLoads.current.clear();
        cursorPagination.current.reset();
        if (listSortKey !== "[]") cursorPagination.current.disableCursor();
        resetPagination();
        preserveRowsDuringNextRefreshRef.current = !purge;
        if (purge) {
          setEmptySourceId(null);
          setGridLoading(enabled);
        }
        withLiveGridApi(gridRef?.current?.api, (api) =>
          api.refreshServerSide({ purge }),
        );
      },
      [enabled, gridRef, resetPagination, listSortKey],
    );
    const continueCursorSearch = useCallback(() => {
      if (!continuationNotice) return;
      if (retryServerSideCursorLoad(gridRef?.current?.api)) {
        setContinuationNotice(null);
      }
    }, [continuationNotice, gridRef]);
    // A list opened from a topic (`topic=<lens>:<id>`): the server narrows
    // the rows to the topic's traces and names it back. Read from the
    // address on each render (the grid re-renders through its URL state).
    const topicParam = projectId
      ? topicParamOf(globalThis.location?.search)
      : null;
    useEffect(() => {
      setTopicFilterMeta("traces", null);
    }, [topicParam]);
    const selectionQueryKey = useMemo(
      () =>
        JSON.stringify({
          filters,
          extraFilters: extraFilters || EMPTY_EXTRA_FILTERS,
          metricFilters: metricFilters || [],
          hasEvalFilter,
          dateInterval,
          projectId,
          enabled,
          showErrors,
          bookmarkedOnly,
          compareType,
          listSortKey,
          topic: topicParam,
        }),
      [
        filters,
        extraFilters,
        metricFilters,
        hasEvalFilter,
        dateInterval,
        projectId,
        enabled,
        showErrors,
        bookmarkedOnly,
        compareType,
        listSortKey,
        topicParam,
      ],
    );
    const filterRequestKey = useMemo(
      () =>
        JSON.stringify({
          responseVersion: "capture-coverage-v1",
          selectionQueryKey,
          requestedAttributeKeys: requestedAttributeKeysKey,
          pageSize,
        }),
      [selectionQueryKey, requestedAttributeKeysKey, pageSize],
    );
    const { handoffToFirstPageRequest, transitionLoading } =
      useImmediateGridQueryTransition({
        enabled,
        filterRequestKey,
        gridRef,
        resetPagination,
      });
    const clearSelection = useCallback(() => {
      const api = gridRef?.current?.api;
      withLiveGridApi(api, (liveApi) => {
        liveApi.deselectAll?.();
        liveApi.setServerSideSelectionState?.({
          selectAll: false,
          toggledNodes: [],
        });
      });
      setSelectedAll(false);
      useTraceGridStore.setState({
        selectAll: false,
        toggledNodes: [],
      });
    }, [gridRef]);
    const previousSelectionQueryKeyRef = useRef(selectionQueryKey);
    useEffect(() => {
      if (previousSelectionQueryKeyRef.current !== selectionQueryKey) {
        clearSelection();
      }
      previousSelectionQueryKeyRef.current = selectionQueryKey;
    }, [clearSelection, selectionQueryKey]);
    // Listen for refresh events from the header reload button
    useEffect(() => {
      // A same-query manual refresh keeps the last exact rows visible until
      // their replacement is complete. Filter/range changes replace the
      // datasource so rows from a different query are never presented as
      // current.
      const manualRefresh = () => refreshGrid(false);
      const autoRefresh = (event) => {
        if (!enabled) return;
        const isPassive = Boolean(event?.detail?.passive);
        if (isPassive && !sourceConfirmed) return;
        // A cost search can walk many cursors. Even a tick just after it
        // settles would discard that work and start again at the newest row.
        // Keep focus refreshes, explicit polling and Reload available.
        if (isPassive && event.detail.reason === "interval" && hasCostFilter) {
          return;
        }
        if (
          isPassive &&
          typeof document !== "undefined" &&
          document.visibilityState === "hidden"
        ) {
          return;
        }
        if (page > 1) {
          if (!isPassive) {
            dispatchObservePageChanged(page);
          }
          return;
        }
        // A held read has already left the in-flight map; it is still active.
        if (inFlightPageLoads.current.size > 0 || hasHeldRequests()) return;
        // A paused search keeps its checkpoint until the person continues it
        // or reloads: a refresh would start it again from the newest trace.
        if (isPassive && continuationNotice) return;
        refreshGrid(false);
      };
      // Independent freshness fallback when polling is off or TraceGrid is
      // mounted without ObserveHeader: refresh page 1 when the tab returns.
      const handleVisibilityRefresh = () => {
        if (
          !enabled ||
          !sourceConfirmed ||
          page > 1 ||
          continuationNotice ||
          document.visibilityState !== "visible" ||
          inFlightPageLoads.current.size > 0 ||
          hasHeldRequests() ||
          !canRunPassiveListRefresh(FOCUS_LIST_REFRESH_MIN_GAP_MS)
        ) {
          return;
        }
        markPassiveListRefresh();
        refreshGrid(false);
      };
      // A manual "Reload rows" reloads on any page; the timer defers.
      const listRefresh = (event) =>
        event?.detail?.manual ? manualRefresh() : autoRefresh(event);
      window.addEventListener("observe-refresh", manualRefresh);
      window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);
      document.addEventListener("visibilitychange", handleVisibilityRefresh);
      return () => {
        window.removeEventListener("observe-refresh", manualRefresh);
        window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);
        document.removeEventListener(
          "visibilitychange",
          handleVisibilityRefresh,
        );
      };
    }, [
      continuationNotice,
      enabled,
      hasCostFilter,
      hasHeldRequests,
      page,
      refreshGrid,
      sourceConfirmed,
    ]);

    // Keep the explicit reset event aligned with query-bound invalidation: both
    // paths clear AG Grid, the mirrored store, and the local header state.
    useEffect(() => {
      window.addEventListener("observe-reset-selection", clearSelection);
      return () =>
        window.removeEventListener("observe-reset-selection", clearSelection);
    }, [clearSelection]);

    const defaultColDef = useMemo(
      () => ({
        lockVisible: true,
        filter: false,
        resizable: true,
        suppressHeaderMenuButton: true,
        suppressHeaderFilterButton: true,
        suppressHeaderContextMenu: true,
        suppressMovable: false,
        flex: 1,
        minWidth: 80,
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
            setExtraFilters,
            setOpenQuickFilter,
            setFilterOpen,
          ),
        },
      }),
      [setFilterOpen, setExtraFilters],
    );

    const { role } = useAuthContext();
    // Viewers can browse traces but not edit tags or bookmarks — gate cell affordances.
    const canEditTags = Boolean(
      RolePermission.OBSERVABILITY[PERMISSIONS.CREATE_EDIT_PROJECT]?.[role],
    );
    const canBookmark = canEditTags;
    // Tells cell renderers (e.g. TagsCell) they are on the trace grid (so tag
    // edits target the trace, not its root span) and whether the role may edit.
    const addSkillFilters = useCallback(
      (build) =>
        setExtraFilters?.((previous) => {
          const current = previous || [];
          const additions = build(current).map((item) => ({
            ...item,
            id: getRandomId(),
          }));
          return additions.length ? [...current, ...additions] : current;
        }),
      [setExtraFilters],
    );
    const gridContext = useMemo(
      () => ({
        entityType: "trace",
        projectId,
        canBookmark,
        canEditTags,
        traceSkills,
        onAddSkillFilters: addSkillFilters,
        onOpenAgent: ({
          agent_key: [projectId, service, agentName],
          agent: name,
        }) => setOpenAgent({ projectId, service, agentName, name }),
      }),
      [projectId, canBookmark, canEditTags, traceSkills, addSkillFilters],
    );
    // Cell renderers read the page's skills from the grid context; redraw the
    // Skills cells when that hydration settles.
    useEffect(() => {
      if (!needsSkillHydration) return;
      withLiveGridApi(gridRef?.current?.api, (api) =>
        api.refreshCells?.({
          columns: [SKILLS_COLUMN_ID, SKILL_AGENT_COLUMN_ID],
          force: true,
        }),
      );
    }, [gridRef, needsSkillHydration, traceSkills.status, traceSkills.byTrace]);

    // The datasource this view last committed. A replaced datasource can still
    // be asked for rows (a retry queued against the old cache, or a load AG Grid
    // scheduled before it saw the replacement). Its getRows closes over the
    // previous filters but reads the new cursor generation and in-flight key,
    // so it would publish the previous query's rows and the current
    // datasource's first page would join that load instead of sending its own.
    // Only an older datasource is refused: AG Grid may call a newer one before
    // this view's layout effect has recorded it.
    const liveDataSourceRef = useRef(null);
    const dataSource = useMemo(
      () => {
        const datasourceRestarts = Math.max(
          0,
          datasourceBuildCountRef.current++,
        );
        inFlightPageLoads.current.clear();
        cursorPagination.current.reset();
        preserveRowsDuringNextRefreshRef.current = false;
        // Reads held for the previous datasource are stale: drop them.
        releaseHeldRequests();
        if (listSortKey !== "[]") cursorPagination.current.disableCursor();
        dataSourceSequence += 1;
        const sequence = dataSourceSequence;
        const source = {
          getRows: async (params) => {
            const liveSource = liveDataSourceRef.current;
            if (
              liveSource &&
              (DATA_SOURCE_SEQUENCE.get(liveSource) ?? 0) > sequence
            ) {
              withLiveGridApi(params.api, (api) => {
                params.fail?.();
                // If AG Grid still holds this replaced datasource, give it the
                // current one so the current query is actually requested.
                window.setTimeout(() => {
                  withLiveGridApi(api, (liveApi) => {
                    if (
                      liveApi.getGridOption?.("serverSideDatasource") !== source
                    ) {
                      return;
                    }
                    liveApi.setGridOption(
                      "serverSideDatasource",
                      liveDataSourceRef.current,
                    );
                  });
                }, 0);
              });
              return;
            }
            if (!enabled) {
              // Disabled/unresolved is not an exact empty response. Reporting
              // success here makes AG Grid publish "No traces" without ever
              // calling the list API.
              withLiveGridApi(params.api, () => params.fail?.());
              return;
            }
            let requestCompleted = false;
            const finishRequest = (result) => {
              if (requestCompleted) return;
              requestCompleted = true;
              if (result) params.success(result);
              else params.fail();
            };
            let pageNumber = 0;
            let loadingRequestId = null;
            let firstPageRequestId = null;
            let pageLoadRequestId = null;
            let pageLoadSucceeded = false;
            let pageLoadRowCount = 0;
            let requestGeneration = null;
            let requestPageSize = pageSize;
            let firstPageStartedAt = null;
            let waitedForProjectDetail = false;
            let continuationPending = false;
            try {
              if (!isGridApiLive(params.api)) return;
              loadingRequestId = ++loadingRequestRef.current;
              setLoading(true);
              const { request } = params;
              requestGeneration = cursorPagination.current.generation();

              requestPageSize = request.endRow - request.startRow;
              pageNumber = Math.floor(request.startRow / requestPageSize);
              pageLoadRequestId = beginPageLoad(pageNumber);
              if (pageNumber === 0) {
                firstPageStartedAt = Date.now();
                handoffToFirstPageRequest(filterRequestKey);
                firstPageRequestId = ++firstPageRequestRef.current;
                const preserveExistingRows =
                  preserveRowsDuringNextRefreshRef.current;
                preserveRowsDuringNextRefreshRef.current = false;
                if (!preserveExistingRows) setGridLoading(true);
                readMessageRef.current = null;
                setReadMessage(null);
                setReadErrorIsBudget(false);
                setContinuationNotice(null);
              }

              const buildParams = (page) =>
                cursorPagination.current.requestParams(page, {
                  // Omit project_id when null — the backend treats absent
                  // project_id as org-scoped (used by the cross-project user
                  // detail page).
                  ...(projectId ? { project_id: projectId } : {}),
                  ...(bookmarkedOnly ? { bookmarked: true } : {}),
                  page_size: requestPageSize,
                  ...(listSortKey !== "[]" ? { sort_params: listSortKey } : {}),
                  // JSON preserves attribute paths containing commas. The API
                  // rejects oversized requests; neither side truncates.
                  ...getTraceAttributeRequestParamsFromKey(
                    requestedAttributeKeysKey,
                  ),
                  // `filters`, plus `include_skill_links` on a project list
                  // while skill traces are on. Throws a cancellation, before
                  // any request, when the list has a skill filter and skill
                  // traces turned off since this datasource was built.
                  ...listScope.requestParams(Boolean(projectId)),
                  ...(dateInterval && { interval: dateInterval }),
                  ...(topicParam && { topic: topicParam }),
                });

              const exactPage = await shareInFlightListPage({
                inFlight: inFlightPageLoads.current,
                key: `${requestGeneration}:${pageNumber}`,
                load: () =>
                  loadExactListPage({
                    pagination: cursorPagination.current,
                    pageNumber,
                    targetRowCount: requestPageSize,
                    loadResponse: (signal) =>
                      loadTraceObservePage(buildParams(pageNumber), signal),
                    rowsFromResponse: (response) =>
                      response.data.table.map(boundObserveListRow),
                    metadataFromResponse: (response) => response.data.metadata,
                    compactResponse: compactObserveListResponse,
                    rowIdentity: traceRowIdentity,
                    isCurrent: () =>
                      cursorPagination.current.isCurrent(requestGeneration),
                    nextResponse: (_cursor, signal) => {
                      const nextParams = buildParams(pageNumber);
                      delete nextParams.include_skill_links;
                      return loadTraceObservePage(nextParams, signal);
                    },
                  }),
              });
              // A read started from a remembered source changes nothing
              // (rows, columns, stores, Skills offer) until project detail
              // confirms that source. A released hold drops the response.
              const sourceHold = waitForSourceConfirmation();
              waitedForProjectDetail = Boolean(sourceHold);
              if (sourceHold && !(await sourceHold)) return;
              if (!isGridApiLive(params.api)) return;
              if (!cursorPagination.current.isCurrent(requestGeneration)) {
                // A newer filter/range owns the grid now. Do not let this stale
                // response replace its loading state with an empty overlay.
                finishRequest();
                return;
              }

              const results = exactPage.response;
              const res = results.data;
              const rows = exactPage.rows;
              const metadata = exactPage.metadata;
              if (
                resumePendingListPage({
                  page: exactPage,
                  resume: () => {
                    finishRequest();
                    if (
                      cursorPagination.current.isCurrent(requestGeneration) &&
                      isGridApiLive(params.api)
                    ) {
                      if (params.api?.retryServerSideLoads) {
                        params.api.retryServerSideLoads();
                      } else {
                        params.api?.refreshServerSide?.({ purge: false });
                      }
                    }
                  },
                })
              ) {
                continuationPending = true;
                return;
              }
              const nextReadState = getQueryReadState(results.data);
              if (pageNumber === 0 || nextReadState !== "complete") {
                const nextReadMessage = getListReadMessage({
                  ...results.data,
                  table: rows,
                });
                readMessageRef.current = nextReadMessage;
                setReadMessage(nextReadMessage);
                setReadErrorIsBudget(false);
              }
              const newCols = normalizeConfigKeys(res?.config);

              // Use ref to get latest columns for comparison without triggering dataSource recreation
              // Compare only non-custom columns to avoid unnecessary re-renders
              if (newCols) {
                // The response config is authoritative and has not had saved-
                // view state applied. Capture it even on a cold saved-view load.
                const canonical = getCanonicalColumnSnapshot(newCols);
                if (canonicalOrderRef)
                  canonicalOrderRef.current = canonical.order;
                if (canonicalColumnsRef)
                  canonicalColumnsRef.current = canonical.columns;
                const firstAuthoritativeConfig =
                  authoritativeConfigProjectRef.current !== projectId;
                authoritativeConfigProjectRef.current = projectId;
                const currentColumns = columnsRef.current || [];
                const pending = pendingCustomColumnsRef?.current || [];
                // Diff by ID set — order isn't a schema change (TH-4996).
                const newIds = new Set(newCols.map((c) => c.id));
                // A persisted custom may now be a first-class API field. Count
                // that id as represented so the collision alias doesn't make
                // every subsequent page look like a schema change.
                const currentIdSet = new Set(
                  currentColumns
                    .filter(
                      (column) =>
                        column.groupBy !== "Custom Columns" ||
                        newIds.has(column.id),
                    )
                    .map((column) => column.id),
                );
                const idSetChanged =
                  newIds.size !== currentIdSet.size ||
                  [...newIds].some((id) => !currentIdSet.has(id));
                const hasPending = pending.length > 0;
                if (idSetChanged || hasPending || firstAuthoritativeConfig) {
                  if (pending.length > 0 && pendingCustomColumnsRef) {
                    pendingCustomColumnsRef.current = [];
                  }
                  setColumns(
                    mergeColumnsWithAuthoritativeConfig(
                      currentColumns,
                      newCols,
                      pending,
                    ),
                  );
                }
              }

              const totalState = getListTotalState(metadata);
              params.api.totalRowCount = totalState.totalRowCount;
              params.api.totalRowCountLowerBound =
                totalState.totalRowCountLowerBound;
              params.api.totalRowCountIsLowerBound =
                totalState.totalRowCountIsLowerBound;
              useTraceGridStore.setState(totalState);

              const isLastPage = exactPage.isLastPage;
              const discoveredRowCount = publishPage({
                request,
                rows,
                isLastPage,
                metadata,
              });

              if (pageNumber === 0) {
                setEmptySourceId(
                  discoveredRowCount === 0 && nextReadState === "complete"
                    ? sequence
                    : null,
                );
              }
              finishRequest({
                rowData: rows,
                rowCount: discoveredRowCount,
              });
              // The page's rows' topics, in one lookup.
              loadPageTopics(
                topicColumnRef.current,
                { projectId, list: "traces" },
                rows,
              );
              if (pageNumber === 0 && metadata) {
                // Older servers omit the project/window probe.
                const probe =
                  typeof metadata.skill_links_exist === "boolean"
                    ? metadata.skill_links_exist
                    : null;
                setSkillLinksExist(probe);
                if (probe !== null) onSkillLinksExistRef.current?.(probe);
              }
              pageLoadSucceeded = true;
              pageLoadRowCount = rows.length;
              if (pageNumber === 0 && firstPageStartedAt !== null) {
                const elapsedMs = Date.now() - firstPageStartedAt;
                firstPageTelemetryRef.current(requestGeneration, {
                  elapsedMs,
                  firstRowsMs: rows.length > 0 ? elapsedMs : null,
                  transportCalls: exactPage.transportCalls ?? 1,
                  datasourceRestarts,
                  waitedForProjectDetail,
                  outcome: rows.length > 0 ? "rows" : "empty",
                  rowCount: rows.length,
                  pageSize: requestPageSize,
                  grid: "trace",
                });
              }
              setLoadedRowCount(rows.length);
              setContinuationNotice(null);

              // Collect all loaded trace rows for prev/next navigation
              setTimeout(() => {
                if (!isGridApiLive(params.api)) return;
                const traces = [];
                params.api.forEachNode((node) => {
                  if (node.data?.trace_id) {
                    traces.push({
                      traceId: node.data.trace_id,
                      projectId: node.data.project_id || null,
                    });
                  }
                });
                if (traces.length > 0) setVisibleTraces(traces);
                syncShownTraceIdsRef.current?.(params.api);
              }, 0);
            } catch (error) {
              if (isExpectedRequestCancellation(error)) {
                return;
              }
              // An unconfirmed read shows no error state either.
              const sourceHold = waitForSourceConfirmation();
              if (sourceHold && !(await sourceHold)) return;
              if (!isGridApiLive(params.api)) return;
              if (
                requestGeneration !== null &&
                !cursorPagination.current.isCurrent(requestGeneration)
              ) {
                return;
              }
              if (pageNumber === 0) setEmptySourceId(null);
              if (isListCursorContinuationLimitError(error)) {
                // Keep the signed checkpoint and any existing rows. This is a
                // bounded exact read awaiting an explicit retry, not an empty
                // result or a user-visible query failure.
                if (pageNumber === 0 && firstPageStartedAt !== null) {
                  firstPageTelemetryRef.current(requestGeneration, {
                    elapsedMs: Date.now() - firstPageStartedAt,
                    firstRowsMs: null,
                    transportCalls: error?.transportCalls ?? 1,
                    datasourceRestarts,
                    waitedForProjectDetail: Boolean(sourceHold),
                    outcome: "continuation_limit",
                    rowCount: 0,
                    pageSize: requestPageSize,
                    grid: "trace",
                  });
                }
                setContinuationNotice(true);
                finishRequest();
                return;
              }
              if (
                cursorPagination.current.canRecoverFromContinuationError(
                  pageNumber,
                  error,
                )
              ) {
                inFlightPageLoads.current.clear();
                cursorPagination.current.disableCursor();
                finishRequest();
                params.api?.refreshServerSide?.({ purge: true });
                return;
              }
              if (pageNumber === 0 && firstPageStartedAt !== null) {
                firstPageTelemetryRef.current(requestGeneration, {
                  elapsedMs: Date.now() - firstPageStartedAt,
                  firstRowsMs: null,
                  transportCalls: error?.transportCalls ?? 1,
                  datasourceRestarts,
                  waitedForProjectDetail: Boolean(sourceHold),
                  outcome: "error",
                  rowCount: 0,
                  pageSize: requestPageSize,
                  grid: "trace",
                });
              }
              readMessageRef.current = QUERY_FAILED_RETRY_MESSAGE;
              setReadMessage(QUERY_FAILED_RETRY_MESSAGE);
              setReadErrorIsBudget(isAttributeKeyBudgetError(error));
              failServerSideGridRead({ ...params, fail: finishRequest });
            } finally {
              // Completion releases AG Grid's slot even for an obsolete cache.
              // A scheduled continuation owns its callback until resume runs.
              if (!continuationPending) {
                finishRequest();
                if (
                  !pageLoadSucceeded &&
                  requestGeneration !== null &&
                  !cursorPagination.current.isCurrent(requestGeneration)
                ) {
                  // A same-cache refresh (purge: false) cannot re-mark a block
                  // that is still loading, so this obsolete read's fail() just
                  // left it failed. Queue it again for the current generation.
                  retryServerSideCursorLoad(params.api);
                }
              }
              finishPageLoad(pageLoadRequestId, {
                succeeded: pageLoadSucceeded,
                rowCount: pageLoadRowCount,
              });
              if (
                !continuationPending &&
                firstPageRequestId !== null &&
                firstPageRequestId === firstPageRequestRef.current
              ) {
                // Loading ownership follows the newest first-page request, not
                // the cursor generation. A datasource/filter transition may
                // invalidate this request before AG Grid starts its replacement;
                // keeping the old generation guard leaves the controlled overlay
                // stuck forever. A replacement getRows call increments the id and
                // sets loading again, so an older request cannot settle a newer
                // in-flight page.
                setGridLoading(false);
                endObserveListTimers(pageLoadSucceeded ? "ok" : "error");
              }
              if (
                !continuationPending &&
                loadingRequestId !== null &&
                loadingRequestId === loadingRequestRef.current
              ) {
                setLoading(false);
              }
            }
          },
        };
        DATA_SOURCE_SEQUENCE.set(source, sequence);
        return source;
      },
      // Using columnsRef for comparison to avoid adding columns to deps
      // which would cause dataSource recreation on visibility changes
      // eslint-disable-next-line react-hooks/exhaustive-deps
      // eslint-disable-next-line react-hooks/exhaustive-deps
      [
        // Parent views rebuild validated filter arrays while loading column
        // configuration.  Replacing the datasource for an equivalent request
        // resets the cursor generation, so the completed first page is treated
        // as stale and the grid's `loading` state never settles.  The serialized
        // request key changes for every semantic input used above without
        // changing for referential-only parent renders.
        filterRequestKey,
        skillTracesEnabled,
        beginPageLoad,
        finishPageLoad,
        handoffToFirstPageRequest,
        publishPage,
        setLoading,
      ],
    );
    useLayoutEffect(() => {
      liveDataSourceRef.current = dataSource;
    }, [dataSource]);

    const scoredId = scoredLabelId(extraFilters);
    const scoredType = extraFilters?.find?.(
      (filter) => filter?.column_id === scoredId,
    )?.output_type;
    const { columnDefs } = useMemo(() => {
      const displayColumns = (definitions) => {
        // If none of the priority fields are enabled, keep the first saved
        // field rather than showing a blank grid on phones.
        const priorityVisible = definitions.some(
          (col) => !col.hide && PHONE_COLUMN_SIZES.has(col.field),
        );
        const fallback =
          !priorityVisible && definitions.find((col) => !col.hide);
        return definitions.map((col) => ({
          ...col,
          // AG Grid retains the previous visibility when hide is undefined.
          hide: Boolean(
            col.hide ||
              (isPhone &&
                !PHONE_COLUMN_SIZES.has(col.field) &&
                col !== fallback),
          ),
          ...(isPhone && PHONE_COLUMN_SIZES.get(col.field)),
          sortable: canUsageSort && USAGE_SORT_COLUMNS.includes(col.field),
        }));
      };
      const withDisplayTemplateColumn = (defs) => {
        if (!displayTemplate || displayTemplate.enabled === false) return defs;
        return [
          {
            colId: "__saved_view_display_template__",
            headerName: "Custom Display",
            field: "__saved_view_display_template__",
            minWidth: 260,
            flex: 1.5,
            sortable: false,
            filter: false,
            resizable: true,
            cellRenderer: TraceTemplateCell,
            cellRendererParams: { displayTemplate },
          },
          ...defs,
        ];
      };

      const withLeadingColumns = (defs) => [
        ...(isPhone ? [] : [TRACE_BOOKMARK_COLUMN]),
        ...withDisplayTemplateColumn(defs),
      ];

      // If columns are empty → return initial/default columnDefs
      if (!columns || columns.length === 0) {
        // The score the list is narrowed to stands among them, so that its
        // column does not come in later.
        const scored = scoredId
          ? generateAnnotationColumnsForTracing([
              {
                id: scoredId,
                groupBy: "Annotation Metrics",
                annotationLabelType: scoredType,
              },
            ]).map((definition) => ({
              ...definition,
              headerComponent: TRACE_DEFAULT_COLUMNS[0]?.headerComponent,
            }))
          : [];
        return {
          columnDefs: withLeadingColumns(
            displayColumns(
              withScoredColumnsInView(
                [...TRACE_DEFAULT_COLUMNS, ...scored],
                scoredId,
              ),
            ),
          ),
          bottomRow: [],
        };
      }

      // Flat columns — no grouping for eval/annotation metrics
      const bottomRowObj = {};
      const annotationCols = columns.filter(
        (c) => c?.groupBy === "Annotation Metrics",
      );
      // Custom columns flat (ungrouped), in store order.
      const columnDefsResult = [];
      for (const c of columns) {
        if (c?.groupBy === "Annotation Metrics") continue;
        bottomRowObj[c?.id] = c?.average ? `${c?.average}` : null;
        if (c?.id === SKILLS_COLUMN_ID && c?.groupBy === "Custom Columns") {
          // Shown only while skillTraces is on and the list has not reported
          // that the window has no loads; never an attribute column.
          if (skillTracesEnabled && skillLinksExist !== false) {
            columnDefsResult.push(skillsColumnDef(c));
          }
          continue;
        }
        if (c?.groupBy === "Custom Columns") {
          const colDef = getTraceListColumnDefs(c);
          columnDefsResult.push({
            ...colDef,
            minWidth: 200,
            flex: 1,
            ...(skillTracesEnabled && c.id === SKILL_AGENT_COLUMN_ID
              ? { cellRendererSelector: () => ({ component: SkillAgentCell }) }
              : {}),
          });
          continue;
        }
        columnDefsResult.push(getTraceListColumnDefs(c));
      }

      // Add annotation columns as flat columns (not grouped)
      const annotationColumns = generateAnnotationColumnsForTracing(
        annotationCols,
        showMetricsIds,
      );
      if (annotationColumns?.length > 0) {
        // Flatten: extract children from annotation groups
        for (const group of annotationColumns) {
          if (group.children) {
            columnDefsResult.push(...group.children);
          } else {
            columnDefsResult.push(group);
          }
        }
      }
      if (topicDef) columnDefsResult.push(topicDef);
      return {
        columnDefs: withLeadingColumns(
          displayColumns(
            withScoredColumnsInView(columnDefsResult, scoredId),
          ),
        ),
        bottomRow: [
          {
            ...bottomRowObj,
          },
        ],
      };
    }, [
      columns,
      showMetricsIds,
      canUsageSort,
      skillTracesEnabled,
      skillLinksExist,
      isPhone,
      displayTemplate,
      topicDef,
      scoredId,
      scoredType,
    ]);

    useEffect(() => {
      return () => resetMetricIds();
    }, [resetMetricIds]);

    const onColumnMoved = useCallback(
      (params) => {
        if (!params.finished) return;
        // User drags only; programmatic moves would feed back into setColumns.
        if (params.source !== "uiColumnMoved") return;

        const newOrder = params.api
          .getColumnState()
          .map((s) => s.colId)
          .filter(
            (id) =>
              id !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN &&
              id !== TRACE_BOOKMARK_COLUMN_ID,
          );

        const byId = new Map(columns.map((c) => [c.id, c]));
        const reordered = newOrder.map((id) => byId.get(id)).filter(Boolean);
        const matched = new Set(newOrder);
        const unmatched = columns.filter((c) => !matched.has(c.id));
        const next = [...reordered, ...unmatched];

        const changed =
          next.length !== columns.length ||
          next.some((c, i) => c.id !== columns[i]?.id);
        if (changed) setColumns(next);
      },
      [columns, setColumns],
    );
    const getLoadedRowIds = useCallback((api) => {
      const ids = [];
      api?.forEachNode?.((node) => {
        if (node?.id && node.data?.trace_id) {
          ids.push(node.id);
        }
      });
      return ids;
    }, []);

    const syncExplicitBookmarkedSelection = useCallback(
      (api, excludedIds = []) => {
        const excluded = new Set(excludedIds || []);
        const loadedIds = getLoadedRowIds(api).filter(
          (id) => !excluded.has(id),
        );
        api?.setServerSideSelectionState?.({
          selectAll: false,
          toggledNodes: loadedIds,
        });
        setSelectedAll(loadedIds.length > 0);
        useTraceGridStore.setState({
          toggledNodes: loadedIds,
          selectAll: false,
        });
      },
      [getLoadedRowIds],
    );

    const onSelectionChanged = useCallback(
      (params) => {
        if (!isGridApiLive(params.api)) return;
        // In server-side row model, ssState.toggledNodes is authoritative —
        // an empty array is a valid, meaningful state (e.g. when selectAll is
        // true, [] means "no deselections, everything is selected"). Only
        // fall back to getSelectedNodes() in client-side mode.
        const isServerSide =
          typeof params.api.getServerSideSelectionState === "function";
        const ssState = isServerSide
          ? params.api.getServerSideSelectionState() || {}
          : {};
        // Filter-mode bulk endpoints (annotation queue & add-to-dataset) do not
        // yet accept a `bookmarked` scope flag. While `bookmarkedOnly` is active,
        // keep selection explicit to loaded bookmarked row IDs instead of
        // inverted server-side select-all so non-bookmarked rows are never sent.
        if (bookmarkedOnly && isServerSide && ssState.selectAll) {
          syncExplicitBookmarkedSelection(params.api, ssState.toggledNodes);
          return;
        }
        const selectedNodes = params.api.getSelectedNodes?.() || [];
        const idsFromNodes = selectedNodes
          .map((n) => n.data?.trace_id)
          .filter(Boolean);
        const toggled = isServerSide
          ? ssState.toggledNodes || []
          : idsFromNodes;
        if (bookmarkedOnly && toggled.length === 0) {
          setSelectedAll(false);
        }
        useTraceGridStore.setState({
          toggledNodes: toggled,
          selectAll: bookmarkedOnly ? false : !!ssState.selectAll,
        });
      },
      [bookmarkedOnly, syncExplicitBookmarkedSelection],
    );

    const handleCellClick = useCallback(
      (event) => {
        if (!event?.node?.id) {
          //disguard clicks on empty rows
          return;
        }
        // A regular grid click must not inherit the one-shot eval focus from
        // a previous eval-cell click. Use removeValue rather than serializing
        // a null query value so shared URLs stay clean.
        removeEvalFocus();
        if (event?.column?.getColId?.() === TRACE_BOOKMARK_COLUMN_ID) return;
        if (RENDERER_CONFIG.tagColumns.includes(event?.column?.getColId()))
          return;
        if (event?.event?.target?.closest?.("[data-skill-agent]")) return;
        // A topic chip opens its topic, not the trace.
        if (event?.event?.target?.closest?.("[data-topic-chip]")) return;
        // A Skills chip adds a filter or opens its menu. AG Grid's native
        // click listener runs before React's, so the chip's own
        // stopPropagation cannot keep the trace drawer from opening.
        if (
          event?.column?.getColId?.() === SKILLS_COLUMN_ID &&
          event?.event?.target?.closest?.("[data-skill-chip]")
        ) {
          return;
        }
        if (
          event.column.getColId() === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN
        ) {
          const selected = event.node.isSelected();
          event.node.setSelected(!selected);
          // Belt-and-suspenders: AG Grid v32+'s new rowSelection API can
          // silently drop the selectionChanged event when node.setSelected
          // is called manually in a serverSide row model. Mirror the
          // onSelectionChanged logic — trust server-side state verbatim so
          // toggling under selectAll correctly inverts the selection.
          setTimeout(() => {
            if (!isGridApiLive(event.api)) return;
            const isServerSide =
              typeof event.api.getServerSideSelectionState === "function";
            const ssState = isServerSide
              ? event.api.getServerSideSelectionState() || {}
              : {};
            if (bookmarkedOnly && isServerSide && ssState.selectAll) {
              syncExplicitBookmarkedSelection(event.api, ssState.toggledNodes);
              return;
            }
            const nodes = event.api.getSelectedNodes?.() || [];
            const idsFromNodes = nodes
              .map((n) => n.data?.trace_id)
              .filter(Boolean);
            const toggled = isServerSide
              ? ssState.toggledNodes || []
              : idsFromNodes;
            useTraceGridStore.setState({
              toggledNodes: toggled,
              selectAll: bookmarkedOnly ? false : !!ssState.selectAll,
            });
          }, 0);
          return;
        }

        const traceId = event?.data?.trace_id;
        if (!traceId) {
          return;
        }
        // Pin detail to the row's project: without a route project (the
        // cross-project user page) an unpinned read serves the newest copy
        // of this trace id in any project.
        const rowProjectId = event.data.project_id;
        const sourceColumn = event.column?.getColDef?.()?.context?.sourceColumn;
        if (sourceColumn?.groupBy === "Evaluation Metrics") {
          setEvalFocus(true);
        }
        setTraceDetailDrawerOpen({
          traceId: traceId,
          ...(rowProjectId ? { projectId: rowProjectId } : {}),
          filters: filters,
        });

        // trackEvent(Events.observeTraceidClicked);
      },
      [
        bookmarkedOnly,
        filters,
        removeEvalFocus,
        setEvalFocus,
        setTraceDetailDrawerOpen,
        syncExplicitBookmarkedSelection,
      ],
    );

    const handleOpenPhoneTrace = useCallback(
      (row) => {
        const traceId = row?.trace_id;
        if (!traceId) return;
        removeEvalFocus();
        setTraceDetailDrawerOpen({
          traceId,
          ...(row.project_id ? { projectId: row.project_id } : {}),
          filters,
        });
      },
      [filters, removeEvalFocus, setTraceDetailDrawerOpen],
    );

    const fullWidthCellRendererParams = useMemo(
      () =>
        showPhoneCards
          ? {
              openTrace: handleOpenPhoneTrace,
              onSelectionChanged,
            }
          : undefined,
      [showPhoneCards, handleOpenPhoneTrace, onSelectionChanged],
    );

    const isFullWidthRow = useMemo(
      () =>
        showPhoneCards ? ({ rowNode }) => Boolean(rowNode?.data) : undefined,
      [showPhoneCards],
    );

    const shouldDisable = useMemo(() => {
      return (
        openReplaySessionDrawer?.[REPLAY_MODULES.TRACES] &&
        currentStep > 0 &&
        validatedSteps[currentStep - 1]
      );
    }, [openReplaySessionDrawer, currentStep, validatedSteps]);
    // A non-purging refresh of an empty store inserts a loading row. Keep
    // the confirmed empty overlay until this datasource publishes new results.
    const showEmpty = emptySourceId === DATA_SOURCE_SEQUENCE.get(dataSource);
    const isGridReadPending = transitionLoading || (gridLoading && !showEmpty);
    const isQueryError = readMessage === QUERY_FAILED_RETRY_MESSAGE;

    // After every hook: the paused list mounts no grid, so nothing reads it.
    // Both returns are rooted at a Box holding gridElementRef, so React keeps
    // one root element across a pause and useFitHeight, which reads the ref
    // once, goes on measuring the mounted list.
    if (listScope.blocked) {
      return (
        <Box
          ref={gridElementRef}
          sx={{
            height: fitHeight ? `${fitHeight}px` : "calc(100vh - 270px)",
            display: "flex",
            flexDirection: "column",
          }}
        >
          <SkillFilterPausedState />
        </Box>
      );
    }

    return (
      <Box
        ref={gridElementRef}
        onPointerEnter={LazyTraceDetailDrawer.preload}
        onFocusCapture={LazyTraceDetailDrawer.preload}
        sx={{
          height: fitHeight ? `${fitHeight}px` : "calc(100vh - 270px)",
          display: "flex",
          flexDirection: "column",
          ...(showPhoneCards && {
            "& .ag-pinned-left-cols-container": {
              visibility: "hidden",
              pointerEvents: "none",
            },
          }),
        }}
        className={cellHeight && cellHeight !== "Short" ? "cell-wrap" : ""}
      >
        {isPhone && (
          <Box
            sx={{
              display: "flex",
              justifyContent: "flex-end",
              px: 1,
              py: 0.5,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              aria-pressed={showPhoneCards}
              onClick={() => setPhoneCardsEnabled((prev) => !prev)}
            >
              Trace cards
            </Button>
          </Box>
        )}
        {readMessage && !isQueryError && (
          <Box
            role="status"
            sx={{
              px: 1.5,
              py: 0.75,
              fontSize: 11,
              color: "warning.main",
              bgcolor: "warning.lighter",
              borderBottom: "1px solid",
              borderColor: "warning.light",
            }}
          >
            {readMessage}
          </Box>
        )}
        {needsSkillHydration && enabled && projectId && (
          <TracePageSkillsProbe
            projectId={projectId}
            traceIds={pageTraceIds}
            onChange={setTraceSkillsState}
          />
        )}
        <ListCursorContinuationNotice
          pending={Boolean(continuationNotice)}
          onContinue={continueCursorSearch}
        />
        {isQueryError && (
          <ErrorState
            role="alert"
            title="Couldn't load traces"
            detail={
              readErrorIsBudget ? ATTRIBUTE_KEY_BUDGET_MESSAGE : readMessage
            }
            onRetry={readErrorIsBudget ? undefined : () => refreshGrid(true)}
            action={
              readErrorIsBudget && onEditCustomColumns ? (
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  onClick={onEditCustomColumns}
                >
                  Edit custom columns
                </Button>
              ) : undefined
            }
            sx={{ flex: 1 }}
          />
        )}
        <Box
          sx={{
            display: isQueryError ? "none" : "flex",
            ...(showEmpty && {
              "& .ag-row-loading, & .ag-skeleton-container": {
                visibility: "hidden",
              },
            }),
            flex: 1,
            minHeight: 0,
            flexDirection: "column",
          }}
        >
          <AgGridReact
            key={`trace-grid-${pageSize}`}
            style={{ flex: 1, minHeight: 0 }}
            containerStyle={
              showPhoneCards && loadedRowCount > 0
                ? { height: loadedRowCount * TRACE_CARD_ROW_HEIGHT + 33 }
                : undefined
            }
            className={`clean-data-table ${continuationNotice ? "ag-grid-cursor-paused" : ""} ${shouldDisable ? "ag-grid-disabled" : ""}`}
            theme={agTheme}
            animateRows={false}
            headerHeight={showPhoneCards ? 0 : 32}
            ref={gridRef}
            rowHeight={
              showPhoneCards
                ? TRACE_CARD_ROW_HEIGHT
                : userTraceRowHeightMapping[cellHeight]?.height ?? 40
            }
            suppressHorizontalScroll={showPhoneCards || undefined}
            isFullWidthRow={isFullWidthRow}
            fullWidthCellRenderer={showPhoneCards ? TracePhoneCard : undefined}
            fullWidthCellRendererParams={fullWidthCellRendererParams}
            columnDefs={columnDefs}
            defaultColDef={defaultColDef}
            context={gridContext}
            tooltipShowDelay={0}
            tooltipHideDelay={2000}
            tooltipInteraction={true}
            rowSelection={{ mode: "multiRow", enableClickSelection: false }}
            pagination={true}
            paginationPageSize={pageSize}
            paginationPageSizeSelector={false}
            suppressPaginationPanel={true}
            cacheBlockSize={pageSize}
            maxBlocksInCache={OBSERVE_GRID_MAX_BLOCKS_IN_CACHE}
            maxConcurrentDatasourceRequests={
              OBSERVE_GRID_MAX_CONCURRENT_REQUESTS
            }
            rowBuffer={5}
            suppressServerSideFullWidthLoadingRow={true}
            rowModelType="serverSide"
            serverSideDatasource={dataSource}
            // Keep page-transition feedback in CursorGridPagination. Feeding the
            // same flag back into AG Grid suppresses the target rows whose paint
            // is used to finish that transition.
            loading={isGridReadPending}
            activeOverlay={showEmpty ? "agNoRowsOverlay" : undefined}
            noRowsOverlayComponent={() =>
              isGridReadPending || continuationNotice
                ? null
                : NoRowsOverlay(
                    readMessageRef.current ||
                      (showErrors ? "No error found" : "No traces found"),
                  )
            }
            onSortChanged={({ api }) => {
              const next = api
                .getColumnState()
                .filter((column) => column.sort)
                .sort((a, b) => (a.sortIndex ?? 0) - (b.sortIndex ?? 0))
                .map((column) => ({
                  column_id: column.colId,
                  direction: column.sort,
                }));
              setUsageSort((previous) =>
                JSON.stringify(previous) === JSON.stringify(next)
                  ? previous
                  : next,
              );
            }}
            onCellClicked={handleCellClick}
            onViewportChanged={
              skillTracesEnabled
                ? ({ api }) => syncShownTraceIds(api)
                : undefined
            }
            onPaginationChanged={
              skillTracesEnabled
                ? ({ api }) => syncShownTraceIds(api)
                : undefined
            }
            onSelectionChanged={onSelectionChanged}
            onColumnMoved={onColumnMoved}
            onColumnHeaderClicked={(event) => {
              if (
                event.column.colId !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN
              ) {
                return;
              }
              if (!isGridApiLive(event.api)) return;

              if (bookmarkedOnly) {
                const currentState =
                  typeof event.api.getServerSideSelectionState === "function"
                    ? event.api.getServerSideSelectionState() || {}
                    : {};
                const loadedIds = getLoadedRowIds(event.api);
                const currentSelected = new Set(
                  currentState.toggledNodes || [],
                );
                const allLoadedSelected =
                  loadedIds.length > 0 &&
                  loadedIds.every((id) => currentSelected.has(id));
                if (selectedAll || allLoadedSelected) {
                  event.api.deselectAll();
                  event.api.setServerSideSelectionState?.({
                    selectAll: false,
                    toggledNodes: [],
                  });
                  setSelectedAll(false);
                  useTraceGridStore.setState({
                    selectAll: false,
                    toggledNodes: [],
                  });
                } else {
                  syncExplicitBookmarkedSelection(event.api);
                }
                return;
              }

              if (selectedAll) {
                event.api.deselectAll();
                setSelectedAll(false);
              } else {
                event.api.selectAll();
                setSelectedAll(true);
              }
            }}
            statusBar={statusBar}
            blockLoadDebounceMillis={300}
            // Without a route project (the user page) rows span projects and
            // one trace id can be listed once per project.
            getRowId={(d) =>
              getTraceGridRowId(d?.data, { crossProject: !projectId })
            }
            getRowStyle={(params) => {
              if (
                params.data?.trace_id &&
                params.data.trace_id === activeTraceId &&
                (!activeTraceProjectId ||
                  params.data.project_id === activeTraceProjectId)
              ) {
                return { backgroundColor: theme.palette.action.selected };
              }
              return null;
            }}
          />
        </Box>
        <CursorGridPagination
          disabled={
            !enabled ||
            gridLoading ||
            isPageLoading ||
            Boolean(continuationNotice)
          }
          loading={isPageLoading}
          page={page}
          pageSize={pageSize}
          endUnknown={endUnknown}
          furthestPage={furthestPage}
          hasMore={hasMore}
          provenNext={provenNext}
          onPageChange={goToPage}
          onPageSizeChange={changePageSize}
        />
        {shownAgent && (
          <React.Suspense fallback={null}>
            <AgentPanel
              open
              agent={shownAgent}
              onClose={() => setOpenAgent(null)}
            />
          </React.Suspense>
        )}
        {!hideDetailDrawer && detailDrawerMounted && (
          <React.Suspense fallback={null}>
            <LazyTraceDetailDrawer
              refreshGrid={refreshGrid}
              displayTemplate={displayTemplate}
            />
          </React.Suspense>
        )}
        <NumberQuickFilterPopover
          open={Boolean(openQuickFilter)}
          filterData={openQuickFilter}
          onClose={() => setOpenQuickFilter(null)}
          setFilters={setFilters}
        />
      </Box>
    );
  },
);

TraceGrid.displayName = "TraceGrid";

TraceGrid.propTypes = {
  filters: PropTypes.array,
  onSkillLinksExist: PropTypes.func,
  columns: PropTypes.array,
  setColumns: PropTypes.func,
  setFilters: PropTypes.func,
  setFilterOpen: PropTypes.func,
  setLoading: PropTypes.func,
  compareType: PropTypes.string,
  hideDetailDrawer: PropTypes.bool,
  projectId: PropTypes.string,
  cellHeight: PropTypes.string,
  hasEvalFilter: PropTypes.bool,
  metricFilters: PropTypes.array,
  runtimeLatencySort: PropTypes.object,
  enabled: PropTypes.bool,
  sourceConfirmed: PropTypes.bool,
  showErrors: PropTypes.bool,
  topicColumn: PropTypes.object,
  bookmarkedOnly: PropTypes.bool,
  onEditCustomColumns: PropTypes.func,
};

export default TraceGrid;
