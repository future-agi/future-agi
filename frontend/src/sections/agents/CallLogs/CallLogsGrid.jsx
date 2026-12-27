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
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import {
  Box,
  Button,
  Link,
  Skeleton,
  Typography,
  useTheme,
} from "@mui/material";
import {
  getCallLogsColumnDefs,
  useCallLogs,
  prefetchCallLogs,
} from "../helper";
import { useAgentDetailsStore } from "../store/agentDetailsStore";
import TestDetailSideDrawer from "src/sections/test-detail/TestDetailDrawer/TestDetailSideDrawer";
import {
  resetState,
  useTestDetailSideDrawerStoreShallow,
} from "src/sections/test-detail/states";
import PropTypes from "prop-types";
import { ShowComponent } from "src/components/show";
import { useShallowToggleAnnotationsStore } from "../store";
import NoRowsOverlay from "src/sections/project-detail/CompareDrawer/NoRowsOverlay";
import { APP_CONSTANTS } from "src/utils/constants";
import {
  getQueryReadMessage,
  getQueryReadState,
} from "src/utils/queryReadState";
import {
  LIST_CURSOR_CONTINUATION_NOTICE,
  createListCursorPagination,
  isListCursorContinuationLimitError,
  isListCursorProtocolError,
} from "src/sections/projects/LLMTracing/listCursorPagination";
import NumberQuickFilterPopover from "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover";
import { applyQuickFilters } from "src/sections/projects/LLMTracing/common";
import { OBSERVE_LIST_DEFAULT_PAGE_SIZE } from "src/config/runtime_limits";
import { dispatchObservePageChanged } from "src/sections/projects/observeEvents";
import {
  getListPagerState,
  hasBufferedOverflowPage,
  pickPagerMetadata,
  pagerMetadataEquals,
} from "src/sections/projects/LLMTracing/listPagerState";
import CursorGridPagination from "src/sections/projects/LLMTracing/CursorGridPagination";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { ROW_HEIGHT } from "src/theme/sizes";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import EmptyContent from "src/components/empty-content";
import { RouterLink } from "src/routes/components";
import { useSimulationAgents } from "src/hooks/useDashboards";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import { agentDetailPath } from "src/sections/agent-playground/connected/detail/agentDetailTabs";
import {
  OBSERVE_KNOWN_ISSUES_URL,
  VOICE_OBSERVE_NOTICE,
} from "src/utils/platformObserveAvailability";
import useFitHeight from "src/hooks/use-fit-height";

// A grid that does not fit to the window hands useFitHeight no element, so it
// never measures and the grid keeps its fixed height.
const NO_FIT_REF = { current: null };

const CELL_HEIGHT_MAP = {
  Short: ROW_HEIGHT.default,
  Medium: 52,
  Large: 68,
  "Extra Large": 88,
};

// Padding matches CallLogsCellRenderer.jsx so custom-col cells align with
// the rest of the row.
const CustomColCellRenderer = (params) => {
  const v = params?.value;
  const display = v == null || v === "" ? "-" : v;
  return (
    <Box
      sx={{
        px: 1.5,
        py: 0.5,
        display: "flex",
        alignItems: "center",
        height: "100%",
      }}
    >
      <Typography variant="body2" sx={{ fontSize: 11 }} noWrap>
        {String(display)}
      </Typography>
    </Box>
  );
};

const CustomColLoadingSkeleton = () => (
  <Skeleton
    variant="rectangular"
    width="80%"
    height={15}
    sx={{ mx: 1, borderRadius: "4px" }}
  />
);

const TERMINAL_CALL_STATUSES = new Set([
  "completed",
  "dropped",
  "ended",
  "error",
  "failed",
  "not-connected",
  "ok",
]);

const isSelectableForAnnotation = (row) => {
  const status = String(row?.status || "").toLowerCase();
  return TERMINAL_CALL_STATUSES.has(status);
};

// Providers whose calls the scheduled job fetches, every 600 s
// (futureagi/tfc/temporal/schedules/tracer.py). LiveKit and code agents have
// no hosted call history, so the fetch line would be wrong for them.
const FETCHED_VOICE_PROVIDERS = new Set([
  "vapi",
  "retell",
  "eleven_labs",
  "bland",
  "twilio",
]);
const OBSERVABILITY_PROVIDERS = apiPath("/tracer/observability-provider/");
const PROVIDER_FETCH_COPY =
  "Calls from your connected provider are fetched about every 10 minutes.";
const KEY_REJECTED_COPY =
  "Last fetch failed: the provider rejected the API key.";
const CHECK_SETTINGS_COPY =
  "Check the API key and assistant ID in your agent's settings";

// The Connected agents Definition tab shows the assistant ID and API key.
const AgentSettingsLink = ({ projectId }) => {
  const { data: agents } = useSimulationAgents();
  const agent = (agents || []).find(
    (candidate) => candidate?.observability_project_id === projectId,
  );
  return (
    <Link
      component={RouterLink}
      href={
        agent?.id
          ? agentDetailPath(agent.id, "definition")
          : CONNECTED_AGENTS_PATH
      }
      sx={{ fontSize: 11, fontWeight: 500 }}
    >
      {CHECK_SETTINGS_COPY}
    </Link>
  );
};

AgentSettingsLink.propTypes = {
  projectId: PropTypes.string,
};

// OBS-SW-110: an empty project call list says how calls from a connected
// provider arrive, whether the provider rejected the key on the last fetch,
// the release notice, and where the key is set.
const ProjectCallsEmptyState = ({ projectId }) => {
  const { data: provider } = useQuery({
    queryKey: ["observabilityProvider", projectId],
    queryFn: () =>
      axios.get(OBSERVABILITY_PROVIDERS, {
        params: { project_id: projectId },
      }),
    select: (response) =>
      (response?.data?.result?.providers || []).find(
        (candidate) => candidate?.enabled,
      ) || null,
    enabled: Boolean(projectId),
    staleTime: 60 * 1000,
    // OBS-SW-171: this overlay shows only while the list is empty, so polling
    // here surfaces a key the provider rejects after the page was opened.
    refetchInterval: 60 * 1000,
    retry: false,
    meta: { errorHandled: true },
  });
  const fetched = FETCHED_VOICE_PROVIDERS.has(provider?.provider);
  const lastStatus = Number(provider?.last_fetch_error?.status_code);
  const syncErrorCode = provider?.sync_health?.last_error_code;
  const keyRejected =
    syncErrorCode === "auth_failed" ||
    lastStatus === 401 ||
    lastStatus === 403;

  return (
    <EmptyContent
      title="No calls found"
      // AG Grid overlays ignore the pointer unless the content opts back in.
      sx={{ pointerEvents: "auto" }}
      description={
        fetched ? (
          <>
            <Box component="span" sx={{ display: "block" }}>
              {PROVIDER_FETCH_COPY}
            </Box>
            {keyRejected && (
              <Box
                component="span"
                sx={{
                  display: "block",
                  mt: 1,
                  color: "status.danger.fg",
                  fontWeight: 500,
                }}
              >
                {KEY_REJECTED_COPY}
              </Box>
            )}
            <Box component="span" sx={{ display: "block", mt: 1 }}>
              {VOICE_OBSERVE_NOTICE}{" "}
              <Link
                href={OBSERVE_KNOWN_ISSUES_URL}
                target="_blank"
                rel="noopener noreferrer"
                sx={{ textDecoration: "underline" }}
              >
                Release notes: Known issues
              </Link>
            </Box>
          </>
        ) : undefined
      }
      action={fetched ? <AgentSettingsLink projectId={projectId} /> : undefined}
    />
  );
};

ProjectCallsEmptyState.propTypes = {
  projectId: PropTypes.string,
};

const CallLogsGrid = React.forwardRef(function CallLogsGrid(
  {
    id,
    params = {},
    onRowClicked = (_params, page, pageLimit) => {},
    module = "simulate",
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
  const queryClient = useQueryClient();
  const [, setEvalFocus, removeEvalFocus] = useUrlState("evalFocus", false);
  const [page, setPage] = useState(1);
  const [pageLimit, setPageLimit] = useState(OBSERVE_LIST_DEFAULT_PAGE_SIZE);
  const [pagerState, setPagerState] = useState({
    hasMore: false,
    provenNext: false,
  });
  const [cursorTransportRevision, advanceCursorTransport] = useState(0);
  const cursorPagination = useRef(
    createListCursorPagination({ pageParam: "page", pageOffset: 1 }),
  );
  const { selectedVersion } = useAgentDetailsStore();
  const cursorQuerySignature = JSON.stringify({
    id,
    module,
    // Project call logs do not use the agent-definition version. Including
    // that unrelated global store value reset the visible page and cursor
    // chain whenever another agent view hydrated its selected version.
    ...(module === "project" ? {} : { selectedVersion }),
    params,
  });
  // LLMTracingView builds request params inline. Keep the latest equivalent
  // object available to effects without making its reference an effect
  // dependency: otherwise any unrelated parent render re-runs a stale
  // next-page prefetch for the same semantic query.
  const paramsRef = useRef(params);
  paramsRef.current = params;
  const [lastCursorQuerySignature, setLastCursorQuerySignature] =
    useState(cursorQuerySignature);
  const [callLogsColumnDefs, setCallLogsColumnDefs] = useState(null);
  const previousConfigRef = useRef({
    configIdentity: undefined,
    showMetricsIds: undefined,
    isLoading: undefined,
  });
  const lastUsableRowsRef = useRef([]);
  const retainedRefreshRowsRef = useRef([]);
  const preserveRowsDuringRefreshRef = useRef(false);
  const { reset: resetToggleAnnotationsStore } =
    useShallowToggleAnnotationsStore((state) => ({
      reset: state.reset,
    }));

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
  // Reset the opaque chain synchronously whenever any query-shaping input
  // changes. A cursor is signed against the complete normalized request, not
  // only the visible filter array.
  if (lastCursorQuerySignature !== cursorQuerySignature) {
    lastUsableRowsRef.current = [];
    retainedRefreshRowsRef.current = [];
    preserveRowsDuringRefreshRef.current = false;
    cursorPagination.current.reset();
    setLastCursorQuerySignature(cursorQuerySignature);
    setPage(1);
  }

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

  const { showMetricsIds } = useShallowToggleAnnotationsStore((state) => ({
    showMetricsIds: state.showMetricsIds,
  }));
  const gridRef = useRef(null);
  const rootRef = useRef(null);
  /* Fill to the bottom of the window from wherever the grid starts. */
  const fitHeight = useFitHeight(fitToWindow ? rootRef : NO_FIT_REF);
  const refreshRows = useCallback(
    ({ preserveRows = false } = {}) => {
      if (module === "project") {
        // Project pages use a forward-only signed cursor chain. Replaying the
        // currently visible page can return a different signed successor, so
        // every explicit refresh starts a new page-one generation. Auto-refresh
        // snapshots the proven page-one rows while that replacement is read.
        preserveRowsDuringRefreshRef.current =
          preserveRows && lastUsableRowsRef.current.length > 0;
        retainedRefreshRowsRef.current = preserveRows
          ? lastUsableRowsRef.current
          : [];
        cursorPagination.current.reset();
        setPage(1);
        if (!preserveRowsDuringRefreshRef.current)
          setPagerState({ hasMore: false, provenNext: false });
        advanceCursorTransport((revision) => revision + 1);
        return true;
      }
      queryClient.invalidateQueries({ queryKey: ["callLogs", module, id] });
      return true;
    },
    [id, module, queryClient],
  );
  const autoRefreshRows = useCallback(() => {
    if (!enabled) return false;
    if (module === "project" && page > 1) {
      dispatchObservePageChanged(page);
      return false;
    }
    return refreshRows({ preserveRows: true });
  }, [enabled, module, page, refreshRows]);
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
  const bufferedPage =
    module === "project"
      ? cursorPagination.current.bufferedVisiblePage(page - 1)
      : null;
  const paginationRequest =
    module === "project"
      ? {
          generation: cursorPagination.current.generation(),
          // Terminal overflow is already buffered by the preceding visible
          // page and intentionally has no continuation cursor.
          params:
            bufferedPage?.metadata?.has_more === false
              ? undefined
              : cursorPagination.current.requestParams(page - 1, {
                  page_size: pageLimit,
                }),
        }
      : { generation: null, params: undefined };
  const { data, isLoading, error, queryKey } = useCallLogs({
    module,
    id: id,
    version: selectedVersion,
    page,
    pageLimit,
    params,
    paginationParams: paginationRequest.params,
    paginationRevision: cursorTransportRevision,
    cursorPagination:
      module === "project" ? cursorPagination.current : undefined,
    paginationGeneration: paginationRequest.generation,
    enabled,
  });
  const exactPage = data?.__exactPage || data?.result?.__exactPage || null;
  useEffect(() => {
    if (data) onPageLoaded?.(data);
  }, [data, onPageLoaded]);
  const hasBufferedSameGenerationError =
    module === "project" &&
    Boolean(error) &&
    cursorPagination.current.isCurrent(paginationRequest.generation) &&
    Boolean(bufferedPage) &&
    !isListCursorProtocolError(error);
  const cursorContinuationPaused =
    module === "project" &&
    (exactPage?.pending === true ||
      isListCursorContinuationLimitError(error) ||
      hasBufferedSameGenerationError);
  const readState = useMemo(
    () =>
      getQueryReadState(data, {
        isError: Boolean(error) && !cursorContinuationPaused,
      }),
    [cursorContinuationPaused, data, error],
  );
  const responseRows = useMemo(
    () =>
      isListCursorContinuationLimitError(error) ||
      hasBufferedSameGenerationError
        ? bufferedPage?.rows || []
        : Array.isArray(data?.results)
          ? data.results
          : [],
    [bufferedPage, data, error, hasBufferedSameGenerationError],
  );
  const hasCursorContinuation =
    module === "project" &&
    (exactPage
      ? exactPage.pending === true || exactPage.isLastPage === false
      : data?.has_more === true &&
        typeof data?.next_cursor === "string" &&
        data.next_cursor.length > 0);
  const readMessage =
    cursorContinuationPaused ||
    responseRows.length > 0 ||
    readState === "sampled" ||
    hasCursorContinuation
      ? null
      : getQueryReadMessage(readState);
  const isCompleteRead = readState === "complete";
  const isUsableListRead =
    !error &&
    (isCompleteRead || responseRows.length > 0 || hasCursorContinuation);
  const hasRetainedRefreshRows =
    preserveRowsDuringRefreshRef.current &&
    retainedRefreshRowsRef.current.length > 0 &&
    (isLoading || Boolean(error));
  const showLoadingSkeletons = isLoading && !hasRetainedRefreshRows;
  // A settled, complete read of a live project grid that found no calls and
  // has nothing more to read: the only state that looks up the provider.
  const showProjectEmptyState =
    module === "project" &&
    enabled &&
    Boolean(data) &&
    !error &&
    !showErrors &&
    !readMessage &&
    !hasCursorContinuation;

  useEffect(() => {
    if (isLoading || error || !data || !isUsableListRead) return;
    lastUsableRowsRef.current = responseRows;
    preserveRowsDuringRefreshRef.current = false;
    retainedRefreshRowsRef.current = [];
  }, [data, error, isLoading, isUsableListRead, responseRows]);

  useEffect(() => {
    if (
      module !== "project" ||
      isLoading ||
      error ||
      !data ||
      !cursorPagination.current.isCurrent(paginationRequest.generation)
    ) {
      return;
    }
    try {
      if (exactPage) {
        return;
      }
      if (responseRows.length === 0 && hasCursorContinuation) {
        cursorPagination.current.recordEmptyContinuation(page - 1, data);
        // Keep the same visible pagination page. The project query key includes
        // the advanced opaque cursor, so this rerender fetches the next bounded
        // transport prefix without flashing an empty page to the user.
        advanceCursorTransport((revision) => revision + 1);
        return;
      }
      cursorPagination.current.recordResponse(page - 1, data);
    } catch (cursorError) {
      if (
        cursorPagination.current.canRecoverFromContinuationError(
          page - 1,
          cursorError,
        )
      ) {
        cursorPagination.current.disableCursor();
        setPage(1);
      }
    }
  }, [
    data,
    error,
    exactPage,
    hasCursorContinuation,
    isLoading,
    module,
    page,
    paginationRequest.generation,
    responseRows.length,
  ]);

  const continueCursorSearch = useCallback(() => {
    if (!cursorContinuationPaused) return;
    advanceCursorTransport((revision) => revision + 1);
  }, [cursorContinuationPaused]);

  // The field list lives with its reader: pickPagerMetadata plucks exactly
  // what getListPagerState consumes, so a field added there is picked up here
  // with no hand-synced copy. Keep the object identity stable across renders
  // that rebuild `data` (this file's own test mocks do) — the pager effect
  // below depends on it, and a fresh object per render would refire it
  // forever.
  const pagerMetadataRef = useRef(null);
  const nextPagerMetadata = pickPagerMetadata(data);
  if (
    pagerMetadataRef.current === null ||
    !pagerMetadataEquals(pagerMetadataRef.current, nextPagerMetadata)
  ) {
    pagerMetadataRef.current = nextPagerMetadata;
  }
  const pagerMetadata = pagerMetadataRef.current;
  const exactPageIsLastPage = exactPage ? exactPage.isLastPage : null;

  useEffect(() => {
    if (isLoading) return;
    if (!isUsableListRead) {
      setPagerState((prev) =>
        prev.hasMore === false && prev.provenNext === false
          ? prev
          : { hasMore: false, provenNext: false },
      );
      return;
    }
    const { hasMore, provenNext } = getListPagerState({
      metadata: pagerMetadata,
      startRow: (page - 1) * pageLimit,
      rowCount: responseRows.length,
    });
    // A page that is not terminal while the transport reports no further
    // search window can only be a terminal response whose surplus rows are
    // already buffered for the next page. Those rows are proven by
    // construction, so they must stay reachable.
    const bufferedOverflowPage = hasBufferedOverflowPage(
      exactPageIsLastPage,
      pagerMetadata,
    );
    const nextHasMore = hasMore || bufferedOverflowPage;
    const nextProvenNext = provenNext || bufferedOverflowPage;
    setPagerState((prev) =>
      prev.hasMore === nextHasMore && prev.provenNext === nextProvenNext
        ? prev
        : { hasMore: nextHasMore, provenNext: nextProvenNext },
    );
  }, [
    exactPageIsLastPage,
    isLoading,
    isUsableListRead,
    page,
    pageLimit,
    pagerMetadata,
    responseRows.length,
  ]);

  // CursorGridPagination is a controlled navigation surface; preserve the
  // reset/dispatch side effects the removed MUI <Pagination> handlers used
  // to run on every explicit user navigation.
  const handlePageChange = useCallback(
    (value) => {
      if (value === page) return;
      preserveRowsDuringRefreshRef.current = false;
      retainedRefreshRowsRef.current = [];
      if (module === "project") dispatchObservePageChanged(value);
      setPage(value);
    },
    [module, page],
  );

  const handlePageSizeChange = useCallback((size) => {
    preserveRowsDuringRefreshRef.current = false;
    retainedRefreshRowsRef.current = [];
    cursorPagination.current.reset();
    setPage(1);
    setPageLimit(size);
  }, []);

  const rows = useMemo(() => {
    if (hasRetainedRefreshRows) return retainedRefreshRowsRef.current;
    if (showLoadingSkeletons) {
      return Array.from({ length: 10 }, (_, index) => ({
        id: index,
        call_summary: "",
        customer_number: "",
        duration_seconds: "",
        overall_score: "",
        status: "",
      }));
    }
    return responseRows;
  }, [hasRetainedRefreshRows, responseRows, showLoadingSkeletons]);

  // Pass full column list to parent (base + eval/annotation) for DisplayPanel.
  // Hidden grids mount before the project source is known. Do not consume
  // their initial config, and do not use column count as a content identity.
  const lastReportedConfigRef = useRef(null);
  useEffect(() => {
    if (!enabled) {
      lastReportedConfigRef.current = null;
      return;
    }
    if (callLogsColumnDefs?.length > 0) {
      const colConfig = callLogsColumnDefs
        .filter((c) => c.field)
        .map((c) => ({
          id: c.field,
          field: c.field,
          name: c.headerName || c.field,
          isVisible: !c.hide,
          groupBy: c.field.match(/^[0-9a-f-]{36}/)
            ? "Evaluation Metrics"
            : "Call Columns",
        }));
      const identity = JSON.stringify([module, id, colConfig]);
      if (identity !== lastReportedConfigRef.current) {
        lastReportedConfigRef.current = identity;
        onConfigLoaded(colConfig);
      }
    }
  }, [callLogsColumnDefs, enabled, id, module, onConfigLoaded]);

  // Numbered agent-definition pages are safe to prefetch. Project pages use
  // a mutable, forward-only signed cursor chain; speculative reads can be
  // replayed by React Query when they become visible, racing the same chain
  // and multiplying expensive list calls.
  useEffect(() => {
    // Decided from this page's own read: pagerState still describes the
    // previous page for a render after a page change, and trusting it here
    // asks for a page past the end.
    const currentPageProvesNext = getListPagerState({
      metadata: pagerMetadata,
      startRow: (page - 1) * pageLimit,
      rowCount: responseRows.length,
    }).provenNext;
    if (
      module !== "project" &&
      isUsableListRead &&
      responseRows.length > 0 &&
      currentPageProvesNext &&
      (!exactPage || exactPage.canPrefetch)
    ) {
      prefetchCallLogs(queryClient, {
        module,
        id,
        version: selectedVersion,
        page: page + 1,
        pageLimit,
        params: paramsRef.current,
      });
    }
  }, [
    page,
    pagerMetadata,
    queryClient,
    module,
    id,
    selectedVersion,
    pageLimit,
    exactPage,
    isUsableListRead,
    responseRows.length,
  ]);

  const configIdentity = JSON.stringify([module, id, data?.config]);
  if (
    previousConfigRef.current.configIdentity !== configIdentity ||
    previousConfigRef.current.showMetricsIds !== showMetricsIds ||
    previousConfigRef.current.isLoading !== showLoadingSkeletons
  ) {
    previousConfigRef.current = {
      configIdentity,
      showMetricsIds,
      isLoading: showLoadingSkeletons,
    };
    setCallLogsColumnDefs(
      getCallLogsColumnDefs(
        rows,
        showLoadingSkeletons,
        null,
        module,
        data?.config,
        showMetricsIds,
      ),
    );
  }

  // Apply external column visibility + add custom columns from parent
  const effectiveDefs = useMemo(() => {
    if (!callLogsColumnDefs) return callLogsColumnDefs;

    const visMap = {};
    const orderIndex = new Map();
    const customCols = [];
    (columnVisibility || []).forEach((c, i) => {
      if (c.field) {
        visMap[c.field] = c.isVisible !== false;
        orderIndex.set(c.field, i);
      }
      if (c.groupBy === "Custom Columns") {
        customCols.push(c);
        // colId key so customs sort into their own store position.
        orderIndex.set(c.id, i);
      }
    });

    const updated = callLogsColumnDefs.map((col) => ({
      ...col,
      ...(col.field && col.field in visMap && { hide: !visMap[col.field] }),
    }));

    // Add column defs for custom columns not already in the grid
    const existingFields = new Set(callLogsColumnDefs.map((c) => c.field));
    const newCustomDefs = customCols
      .filter((c) => !existingFields.has(c.id))
      .map((c) => ({
        headerName: c.name,
        // colId (not field) so AG Grid doesn't deep-resolve the dotted path
        // — list_voice_calls returns flat rows; the valueGetter below handles
        // the resolution.
        colId: c.id,
        flex: 0,
        minWidth: 120,
        hide: c.isVisible === false,
        cellRenderer: showLoadingSkeletons
          ? CustomColLoadingSkeleton
          : CustomColCellRenderer,
        valueGetter: (params) => {
          if (!params.data) return null;
          let value = params.data[c.id];
          if (value === undefined && c.id.includes(".")) {
            value = c.id
              .split(".")
              .reduce((obj, key) => obj?.[key], params.data);
          }
          // /eval-attributes serves Vapi attribute paths with namespace
          // prefixes (call.*, vapi.*) but /list_voice_calls returns them
          // as flat keys. Whitelisted — a generic "drop leading segments"
          // would false-positive on paths like phone_number.id → row.id.
          const VOICE_FLAT_NAMESPACE_PREFIXES = ["call.", "vapi."];
          if (value === undefined) {
            const matchedPrefix = VOICE_FLAT_NAMESPACE_PREFIXES.find((p) =>
              c.id.startsWith(p),
            );
            if (matchedPrefix) {
              value = params.data[c.id.slice(matchedPrefix.length)];
            }
          }
          if (value === undefined || value === null) return null;
          if (Array.isArray(value) || typeof value === "object") {
            return JSON.stringify(value);
          }
          return String(value);
        },
      }));

    // Sort base + custom together so customs sit flat at their own positions.
    const combined = [...updated, ...newCustomDefs];
    combined.sort((a, b) => {
      const ai = orderIndex.get(a?.field ?? a?.colId) ?? Infinity;
      const bi = orderIndex.get(b?.field ?? b?.colId) ?? Infinity;
      return ai - bi;
    });
    return combined;
  }, [callLogsColumnDefs, columnVisibility, showLoadingSkeletons]);
  useEffect(() => {
    return () => {
      resetToggleAnnotationsStore();
    };
  }, []);

  // Propagate reorder to parent so the View columns dropdown stays in sync.
  const onColumnMoved = useCallback(
    (params) => {
      if (
        !params?.finished ||
        !params?.api ||
        typeof onColumnsChange !== "function"
      )
        return;
      // User drags only — a programmatic move would rebuild the shared trace
      // `columns` from this grid's voice-only state and corrupt it.
      if (params.source !== "uiColumnMoved") return;
      const newOrder = (params?.api?.getColumnState() ?? [])
        .map((s) => s.colId)
        .filter((id) => id !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN);

      const cols = columnVisibility || [];
      const byColId = new Map(cols.map((c) => [c.field || c.id, c]));
      const reordered = newOrder.map((id) => byColId.get(id)).filter(Boolean);
      const matched = new Set(newOrder);
      const unmatched = cols.filter((c) => !matched.has(c.field || c.id));
      const next = [...reordered, ...unmatched];

      const sameOrder =
        next.length === cols.length &&
        next.every(
          (c, i) => (c?.field || c?.id) === (cols[i]?.field || cols[i]?.id),
        );
      if (!sameOrder) onColumnsChange(next);
    },
    [columnVisibility, onColumnsChange],
  );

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
        {cursorContinuationPaused && (
          <Box
            role="status"
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 1,
              px: 1.5,
              py: 0.75,
              color: "text.secondary",
              bgcolor: "action.hover",
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Typography variant="caption">
              {LIST_CURSOR_CONTINUATION_NOTICE}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              onClick={continueCursorSearch}
            >
              Continue search
            </Button>
          </Box>
        )}
        {readMessage && (
          <Box
            role="status"
            sx={{
              px: 1.5,
              py: 0.75,
              fontSize: 11,
              color: "status.warning.fg",
              bgcolor: "status.warning.bg",
              borderBottom: "1px solid",
              borderColor: "status.warning.border",
            }}
          >
            {readMessage}
          </Box>
        )}
        {/* Grid fills available space */}
        <Box sx={{ flex: 1, minHeight: 0 }}>
          <AgGridReact
            ref={gridRef}
            className="clean-data-table"
            theme={agTheme}
            rowHeight={CELL_HEIGHT_MAP[cellHeight] || 40}
            columnDefs={effectiveDefs}
            onColumnMoved={onColumnMoved}
            defaultColDef={defaultColDef}
            rowData={rows}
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
              if (cursorContinuationPaused) return null;
              if (showProjectEmptyState)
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
              if (showLoadingSkeletons) return;
              onRowClicked(params, page, pageLimit);
            }}
            onSelectionChanged={
              onSelectionChanged
                ? (event) => {
                    const selectedRows = event.api.getSelectedRows();
                    const traceIds = selectedRows
                      .map((row) => row.trace_id)
                      .filter(Boolean);
                    onSelectionChanged(traceIds);
                    if (onSelectionMeta) {
                      const currentPageSize = rows?.length || 0;
                      // Keep the backend's explicit lower-bound marker with
                      // the count; callers must not present it as exact.
                      const totalMatching =
                        typeof data?.count === "number" ? data.count : null;
                      const unavailableSelectedCount = selectedRows.filter(
                        (row) =>
                          row?.trace_id && !isSelectableForAnnotation(row),
                      ).length;
                      onSelectionMeta({
                        traceIds,
                        selectedCount: traceIds.length,
                        unavailableSelectedCount,
                        isAllOnPageSelected:
                          currentPageSize > 0 &&
                          selectedRows.length === currentPageSize,
                        currentPageSize,
                        // LLMTracingView's "select all matching filter" banner
                        // still reads totalPages as an upper-bound estimate
                        // (totalPages * pageLimit) when the backend hasn't
                        // reported an exact count. Publish only what the
                        // cursor contract has proven — page+1 when a further
                        // page is proven to have rows, otherwise page — never
                        // an unproven guess.
                        totalPages: page + (pagerState.provenNext ? 1 : 0),
                        pageLimit,
                        totalMatching,
                        totalMatchingIsLowerBound:
                          data?.count_is_lower_bound === true,
                      });
                    }
                  }
                : undefined
            }
          />
        </Box>
        <ShowComponent condition={!hideDrawer && module === "project"}>
          <TestDetailSideDrawer
            origin="project"
            drawerQueryKey={queryKey.slice(0, -1)}
          />
        </ShowComponent>
        <ShowComponent condition={!hideDrawer && module === "simulate"}>
          <TestDetailSideDrawer
            drawerQueryKey={queryKey.slice(0, -1)}
            origin={"agent-definition"}
          />
        </ShowComponent>

        <NumberQuickFilterPopover
          open={Boolean(openQuickFilter)}
          filterData={openQuickFilter}
          onClose={() => setOpenQuickFilter(null)}
          setFilters={setExtraFilters}
        />

        <CursorGridPagination
          disabled={isLoading || !isUsableListRead}
          loading={isLoading}
          page={isUsableListRead ? page : 1}
          pageSize={pageLimit}
          hasMore={pagerState.hasMore}
          provenNext={pagerState.provenNext}
          rowCount={isUsableListRead && !isLoading ? responseRows.length : null}
          totalCount={
            isUsableListRead
              ? getListPagerState({
                  metadata: pagerMetadata,
                  startRow: (page - 1) * pageLimit,
                  rowCount: responseRows.length,
                }).exactTotal
              : null
          }
          onPageChange={handlePageChange}
          onPageSizeChange={handlePageSizeChange}
        />
      </Box>
    </Box>
  );
});

export default CallLogsGrid;

CallLogsGrid.propTypes = {
  id: PropTypes.string,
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
