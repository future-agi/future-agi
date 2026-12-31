import { Box, LinearProgress, Link, Skeleton, useTheme } from "@mui/material";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import "src/styles/clean-data-table.css";
import React, {
  useMemo,
  useRef,
  useState,
  useEffect,
  useCallback,
} from "react";
import PropTypes from "prop-types";
import { getRandomId } from "src/utils/utils";
import EmptyContent from "src/components/empty-content";
import ErrorState from "src/components/error-state";
import TotalRowsStatusBar from "src/sections/develop-detail/Common/TotalRowsStatusBar";
import { readQuery, endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { paths } from "src/routes/paths";
import { factsOf } from "../TracesDrawer/sessionModel";
import TracesDrawer from "../TracesDrawer/TracesDrawer";
import { useStepLeft } from "../TracesDrawer/useBackStep";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { getStorage } from "src/hooks/use-local-storage";
import {
  getSessionListColumnDef,
  initialVisibility,
  mergeNonCustomColumns,
} from "./common";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { userTraceRowHeightMapping } from "../UsersView/common";
import {
  DOC_LINKS,
  normalizeConfigKeys,
  toBackendFilters,
} from "src/sections/projects/LLMTracing/common";
import {
  ATTRIBUTE_KEY_BUDGET_MESSAGE,
  getTraceAttributeRequestKey,
  getTraceAttributeRequestParamsFromKey,
  isAttributeKeyBudgetError,
} from "src/sections/projects/LLMTracing/traceAttributeRequest";
import {
  useSessionsGridStore,
  useSessionsGridStoreShallow,
} from "./ReplaySessions/store";
import { APP_CONSTANTS } from "src/utils/constants";
import {
  getListReadMessage,
  getListTotalState,
} from "src/sections/projects/LLMTracing/listTotalMetadata";
import {
  createListCursorPagination,
  isListCursorContinuationLimitError,
  listContinuationParams,
  loadExactListPage,
  retryServerSideCursorLoad,
  resumePendingListPage,
  shareInFlightListPage,
} from "src/utils/listCursorPagination";
import {
  boundObserveListRow,
  compactObserveListResponse,
} from "src/sections/projects/LLMTracing/observeListPayload";
import ListCursorContinuationNotice from "src/sections/projects/LLMTracing/ListCursorContinuationNotice";
import CursorGridPagination from "src/sections/projects/LLMTracing/CursorGridPagination";
import useCursorGridPagination from "src/sections/projects/LLMTracing/useCursorGridPagination";
import {
  dispatchObservePageChanged,
  OBSERVE_LIST_REFRESH_EVENT,
} from "../observeEvents";
import { isExpectedRequestCancellation } from "src/utils/cacheUtils";
import { isGridApiLive, withLiveGridApi } from "src/utils/gridApi";
import {
  OBSERVE_GRID_MAX_BLOCKS_IN_CACHE,
  OBSERVE_GRID_MAX_CONCURRENT_REQUESTS,
} from "src/config/runtime_limits";
import { endObserveListTimers } from "../LLMTracing/observeActionTimers";
import { fromControl } from "src/sections/gateway/components/frame/grid-events";
import { getListPagerState } from "../LLMTracing/listPagerState";
import useGridWalk from "./useGridWalk";
import {
  setTopicFilterMeta,
  topicParamOf,
  useTopicFilterMeta,
} from "src/sections/topics/explore/topicFilterStore";
import {
  loadPageTopics,
  topicColumnDef,
} from "src/sections/topics/explore/observe/topicColumnDef";
import { useTopicLookupStore } from "src/sections/topics/explore/observe/observeTopicColumn";

const getSessionGridThemeParams = (theme) => ({
  columnBorder: false,
  rowVerticalPaddingScale: 2.6,
  headerColumnBorder: false,
  wrapperBorder: { width: 0 },
  wrapperBorderRadius: 0,
  rowBorder: { width: 1, color: theme.palette.border.subtle },
  headerFontSize: "12px",
  headerFontWeight: theme.typography.fontWeightMedium,
  headerBackgroundColor: "transparent",
  headerTextColor: theme.palette.text.primary,
  rowHoverColor: theme.palette.action.hover,
});

const sessionRowIdentity = (row) => {
  const id = row?.session_id || row?.id;
  return id ? `${row?.project_id || ""}:${id}` : null;
};

const readList = (params, signal) =>
  readQuery(endpoints.project.projectSessionList(), { params, signal });
const LIST_PAGE = {
  rowsFromResponse: (response) =>
    (response?.data?.result?.table || []).map(boundObserveListRow),
  metadataFromResponse: (response) => response?.data?.result?.metadata || {},
  compactResponse: compactObserveListResponse,
  rowIdentity: sessionRowIdentity,
};
const failIfUnread = ({ rows, metadata }) => {
  const message = getListReadMessage({ result: { table: rows, metadata } });
  if (message) throw new Error(message);
};

/** Reads a list on that the grid does not show any more, for the session that
 * was opened from it: `rows` are here already, `params` ask for what comes
 * after them, null where nothing does. */
const readAlone = async ({ rows, params }) => {
  if (!params) return { rows, isLast: true, goesOn: null };
  const pagination = createListCursorPagination();
  const page = await loadExactListPage({
    ...LIST_PAGE,
    pagination,
    pageNumber: 0,
    targetRowCount: params.page_size,
    loadResponse: (signal) => readList(params, signal),
    nextResponse: (cursor, signal) =>
      readList(listContinuationParams(params, cursor), signal),
  });
  failIfUnread(page);
  const cursor = page.metadata.next_cursor;
  let after = null;
  if (cursor) after = listContinuationParams(params, cursor);
  else if (!params.cursor) {
    after = { ...params, page_number: params.page_number + 1 };
  }
  return {
    rows: [...rows, ...page.rows],
    isLast: page.isLastPage,
    goesOn: {
      rows: pagination.bufferedVisiblePage(1)?.rows ?? [],
      params: after,
    },
  };
};

const LoadingHeader = () => {
  return <Skeleton variant="text" width={100} height={20} />;
};

// Shown instead of AG Grid's bare "No Rows To Show" when a read finds no
// sessions. AG Grid's no-rows overlay ignores the pointer, so the docs link
// turns pointer events back on to stay clickable.
// A topic filter still sorting its last 30 days shows "Sorting into
// <topic>…" above the list instead; saying no sessions exist under it
// would contradict that.
const SessionsNoRowsOverlay = () => {
  const topicSorting = useTopicFilterMeta((state) =>
    Boolean(state.sessions?.sorting),
  );
  if (topicSorting) return null;
  return (
    <EmptyContent
      title="No sessions in this time range"
      description="Sessions group traces that share a session.id attribute. Add it to your spans to see sessions here, or try a wider time range."
      action={
        <Link
          href={DOC_LINKS.sessions}
          target="_blank"
          rel="noopener noreferrer"
          sx={{ pointerEvents: "auto" }}
        >
          How to add sessions
        </Link>
      }
    />
  );
};

const SessionGrid = React.forwardRef(
  (
    {
      updateObj,
      columns,
      setColumns,
      filters,
      projectId,
      cellHeight,
      onSelectionChanged,
      className,
      onGridReady,
      pendingCustomColumnsRef,
      canonicalOrderRef,
      isOnSavedView = false,
      onUserReorder,
      userIdForUserMode,
      topicColumn,
      onHideColumn,
      hiddenColumnsRef,
    },
    gridApiRef,
  ) => {
    const [open, setOpen] = useState(false);
    useStepLeft("openSession");
    const [currentRowData, setCurrentRowData] = useState(null);
    // What the row knows of the session stands in the screen at once.
    const currentFacts = useMemo(
      () => factsOf(currentRowData, Boolean(currentRowData?.capture_coverage)),
      [currentRowData],
    );
    // The session the open screen shows: Prev and Next go on from the row.
    const [shownId, setShownId] = useState(null);
    const [navigationContext, setNavigationContext] = useState(null);
    const rowNavigationContexts = useRef(new WeakMap());
    const { currentWorkspaceId: workspaceId } = useWorkspace();
    const [continuationNotice, setContinuationNotice] = useState(null);
    // The last read that failed, with the query and the page it was for.
    const [readError, setReadError] = useState(null);
    const activeListReadsRef = useRef(0);
    const inFlightPageLoads = useRef(new Map());
    const cursorPagination = useRef(createListCursorPagination());
    const refreshSettledRef = useRef(null);
    useEffect(
      () => () => {
        // A parent may reuse the forwarded ref for a different grid after unmount.
        cursorPagination.current.reset();
      },
      [],
    );
    const gridElementRef = useRef(null);
    const {
      beginPageLoad,
      endUnknown,
      exactTotal,
      totalAtLeast,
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
      visibleRowCount,
    } = useCursorGridPagination(gridApiRef, gridElementRef);
    // Prev and Next in the open session go through the rows of this grid. It
    // turns its page along, so that the marked row stays in sight.
    const openBeside = (row, rowPage) => {
      setCurrentRowData((was) => ({ ...row, opened: was?.opened ?? 0 }));
      setShownId(row.session_id);
      if (rowPage === null) return;
      if (rowPage + 1 !== page) {
        // Auto refresh is switched off by any page but the first one. Whoever
        // has it on keeps it, and the grid stays where it is.
        if (rowPage === 0 || !getStorage("autoRefresh")) goToPage(rowPage + 1);
        return;
      }
      withLiveGridApi(gridApiRef?.current?.api, (api) => {
        const node = api.getRowNode?.(row.session_id);
        if (node) api.ensureNodeVisible?.(node);
      });
    };
    const isListCurrent = useCallback(
      (generation) => cursorPagination.current.isCurrent(generation),
      [],
    );
    const {
      walk,
      keepPage,
      begin: beginWalk,
    } = useGridWalk({
      shownId: currentRowData?.session_id,
      isCurrent: isListCurrent,
      readAlone,
      onOpen: openBeside,
    });
    const continueCursorSearch = useCallback(() => {
      if (!continuationNotice) return;
      if (retryServerSideCursorLoad(gridApiRef?.current?.api)) {
        setContinuationNotice(null);
      }
    }, [continuationNotice, gridApiRef]);
    const refreshGrid = useCallback(() => {
      // Same-query refresh replaces cached pages, not the currently visible rows.
      const pendingReads = [...inFlightPageLoads.current.values()];
      if (refreshSettledRef.current)
        pendingReads.push(refreshSettledRef.current);
      inFlightPageLoads.current.clear();
      cursorPagination.current.reset();
      const generation = cursorPagination.current.generation();
      const refresh = () => {
        if (!cursorPagination.current.isCurrent(generation)) return;
        resetPagination();
        withLiveGridApi(gridApiRef?.current?.api, (api) =>
          api.refreshServerSide?.({ purge: false }),
        );
      };
      // AG Grid ignores refreshes of a block still loading. Let cancellation
      // release that slot first, even if the transport never acknowledges abort.
      if (pendingReads.length) {
        const settled = Promise.allSettled(pendingReads);
        refreshSettledRef.current = settled;
        settled.then(() => {
          if (refreshSettledRef.current === settled) {
            refreshSettledRef.current = null;
          }
          refresh();
        });
      } else {
        refresh();
      }
    }, [gridApiRef, resetPagination]);
    useEffect(() => {
      const refreshRows = (event) => {
        if (event?.detail?.passive) return;
        if (page > 1) {
          dispatchObservePageChanged(page);
          return;
        }
        if (activeListReadsRef.current > 0) return;
        refreshGrid();
      };
      window.addEventListener("observe-refresh", refreshGrid);
      window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, refreshRows);
      return () => {
        window.removeEventListener("observe-refresh", refreshGrid);
        window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, refreshRows);
      };
    }, [page, refreshGrid]);
    const theme = useTheme();
    const gridThemeParams = useMemo(
      () => getSessionGridThemeParams(theme),
      [theme],
    );
    const agTheme = useAgThemeWith(gridThemeParams);
    const handleDrawerClose = () => setOpen(false);
    // The drawer gives the focus back to the cell that was pressed. After Prev
    // or Next it is the marked row's, also where the grid was turned to another
    // page: one goes on from the session one looked at last.
    const wasOpen = useRef(false);
    useEffect(() => {
      const isClosed = wasOpen.current && !open;
      wasOpen.current = open;
      if (!isClosed) return undefined;
      const timer = setTimeout(() => {
        withLiveGridApi(gridApiRef?.current?.api, (api) => {
          const index = api.getRowNode?.(shownId)?.rowIndex;
          const at = api.getFocusedCell?.();
          const isThere =
            at?.rowIndex === index &&
            gridElementRef.current?.contains(document.activeElement);
          const column =
            at?.column ??
            api
              .getAllDisplayedColumns?.()
              .find(
                (one) =>
                  one.getColId() !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN,
              );
          if (Number.isInteger(index) && column && !isThere) {
            api.setFocusedCell(index, column);
          }
        });
      }, 0);
      return () => clearTimeout(timer);
    }, [open, shownId, gridApiRef]);

    const { toggledNodes, selectAll } = useSessionsGridStoreShallow((s) => ({
      totalRowCount: s.totalRowCount,
      toggledNodes: s.toggledNodes,
      selectAll: s.selectAll,
    }));

    // Track latest columns via ref to avoid recreating dataSource on visibility changes
    const columnsRef = useRef(columns);
    useEffect(() => {
      columnsRef.current = columns;
    }, [columns]);

    // Same trick for updateObj + isOnSavedView — dataSource closes over them
    // once when memoized, but getRows fires on every scroll/refetch and needs
    // the latest values. On a saved view we filter columns by `updateObj`
    // (the view's visibleColumns); on a default tab we fall through to
    // `res.config.isVisible` (the backend's per-project saved visibility).
    // Without this gate the data-fetch overwrites the saved view's columns
    // with the project default on every page load.
    const updateObjRef = useRef(updateObj);
    useEffect(() => {
      updateObjRef.current = updateObj;
    }, [updateObj]);

    const isOnSavedViewRef = useRef(isOnSavedView);
    useEffect(() => {
      isOnSavedViewRef.current = isOnSavedView;
    }, [isOnSavedView]);

    // Mirror columnDefs into a ref so the dataSource's getRows always reads
    // the latest. Without this, the dataSource memo (deps =
    // [filters, projectId, dateInterval]) captures columnDefs ONCE — when
    // columns is still []. That initial columnDefs uses the LoadingHeader
    // skeleton branch (line 107-117), and every subsequent getRows call
    // (page scroll, sort, etc.) writes those skeletons into filteredColumnDefs,
    // causing the header skeletons to flash back in randomly even after
    // proper headers had loaded.
    const columnDefsRef = useRef([]);

    // The Topic column (Insights › Topics), added after the server's
    // columns where Topics is live. A page's rows are looked up together,
    // through a ref so the datasource is not rebuilt when it turns on.
    const topicProjectId = userIdForUserMode ? null : projectId;
    const topicColumnRef = useRef(null);
    useEffect(() => {
      topicColumnRef.current = topicProjectId ? topicColumn : null;
    }, [topicColumn, topicProjectId]);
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
          { projectId: topicProjectId, list: "sessions" },
        ),
      [
        topicEnabled,
        topicVisible,
        topicUnit,
        topicLenses,
        topicFilterLens,
        topicProjectId,
      ],
    );

    // A list narrowed to a topic opens its sessions in that topic's grouping.
    const openedFromTopic = useMemo(
      () => (topicFilterLens ? { lens: topicFilterLens } : undefined),
      [topicFilterLens],
    );
    // A session removed from that topic, or put back, stands in the list, and
    // in its total, as it was read. The open session is walked through that
    // list, so it is read again once it is closed, and on the first page: from
    // another one it would leave the reader's place.
    const moves = useTopicLookupStore((state) => state.moves[projectId] ?? 0);
    const movesRead = useRef(moves);
    useEffect(() => {
      if (movesRead.current === moves) return;
      if (openedFromTopic && (open || page > 1)) return;
      movesRead.current = moves;
      if (openedFromTopic) refreshGrid();
    }, [moves, open, page, openedFromTopic, refreshGrid]);

    const [dateInterval] = useUrlState("dateInterval", "day");

    // Grid Options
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

    const { columnDefs } = useMemo(() => {
      // Case 1: If no columns fetched yet → Return initial default columnDefs
      if (!columns || columns.length === 0) {
        return {
          // The rows come with the columns and are drawn in these first: the
          // known ones as in their own columns, the others not at all.
          columnDefs: Object.keys(updateObj).map((id) => ({
            ...(id in initialVisibility
              ? getSessionListColumnDef({ id, name: id, isVisible: true })
              : { field: id, minWidth: 200, cellRenderer: () => null }),
            headerComponent: LoadingHeader,
          })),
          bottomRow: [],
        };
      }

      const grouping = {};
      const bottomRowObj = {};

      for (const eachCol of columns) {
        // Bucket each custom col alone so it stays flat in its store position
        // (a shared bucket collapsed them together and oscillated the order).
        if (eachCol?.groupBy && eachCol.groupBy !== "Custom Columns") {
          if (!grouping[eachCol?.groupBy]) {
            grouping[eachCol?.groupBy] = [eachCol];
          } else {
            grouping[eachCol?.groupBy].push(eachCol);
          }
        } else {
          grouping[getRandomId()] = [eachCol];
        }
      }

      const columnDefsResult = Object.entries(grouping).flatMap(
        ([group, cols]) => {
          if (group === "Annotation Metrics") {
            return cols.map((c) => {
              bottomRowObj[c?.id] = c?.average ? `${c?.average}` : null;
              return getSessionListColumnDef(c);
            });
          }
          if (cols.length === 1) {
            const c = cols[0];
            bottomRowObj[c?.id] = c?.average ? `${c?.average}` : null;
            return getSessionListColumnDef(c);
          }
          // marryChildren + groupId keep the group movable across rebuilds.
          return {
            headerName: group,
            groupId: group,
            marryChildren: true,
            children: cols.map((c) => {
              bottomRowObj[c?.id] = c?.average ? `Average ${c?.average}` : null;
              return getSessionListColumnDef(c);
            }),
          };
        },
      );

      return {
        columnDefs: topicDef
          ? [...columnDefsResult, topicDef]
          : columnDefsResult,
        bottomRow: [
          {
            ...bottomRowObj,
          },
        ],
      };
    }, [columns, updateObj, topicDef]);

    useEffect(() => {
      columnDefsRef.current = columnDefs;
    }, [columnDefs]);

    const [filteredColumnDefs, setFilteredColumnDefs] = useState([]);

    const cursorQueryKeyRef = useRef(null);
    // Mirrors the `sort_params` derived from `request.sortModel` inside
    // getRows() below, but as component state: a sort click has to reset the
    // frontier (React state owned by useCursorGridPagination), and the
    // frontier cannot be reached from inside the datasource closure. Without
    // this, sorting reset the cursor chain (getRows()'s own queryKey check)
    // but left a stale, now-unreachable frontier page drawn as the pager's
    // boundary.
    const [sortSignature, setSortSignature] = useState("[]");
    const onSortChanged = useCallback(({ api }) => {
      const nextSortModel = (api?.getColumnState?.() || [])
        .filter((column) => column.sort)
        .sort((left, right) => (left.sortIndex ?? 0) - (right.sortIndex ?? 0))
        .map(({ colId, sort }) => ({ column_id: colId, direction: sort }));
      setSortSignature(JSON.stringify(nextSortModel));
    }, []);
    // A list opened from a topic (`topic=<lens>:<id>`): the server narrows
    // the rows to the topic's sessions and names it back. Read from the
    // address on each render (the grid re-renders on every address change,
    // through its URL state).
    const topicParam = userIdForUserMode
      ? null
      : topicParamOf(globalThis.location?.search);
    // The server fills visible custom columns; a change is a new list.
    const requestedAttributeKeysKey = useMemo(
      () => getTraceAttributeRequestKey(columns),
      [columns],
    );
    const paginationRequestKey = useMemo(
      () =>
        JSON.stringify({
          projectId: projectId || null,
          workspaceId,
          userIdForUserMode,
          filters: toBackendFilters(filters),
          dateInterval: dateInterval || null,
          pageSize,
          sortSignature,
          topic: topicParam,
          attributeKeys: requestedAttributeKeysKey,
        }),
      [
        dateInterval,
        filters,
        pageSize,
        projectId,
        workspaceId,
        userIdForUserMode,
        sortSignature,
        topicParam,
        requestedAttributeKeysKey,
      ],
    );
    // Not over another query's list, which is on its way, nor another page.
    const shownReadError =
      readError?.key === paginationRequestKey && readError.page === page
        ? readError
        : null;
    const previousPaginationRequestKeyRef = useRef(paginationRequestKey);
    useEffect(() => {
      if (previousPaginationRequestKeyRef.current !== paginationRequestKey) {
        resetPagination();
      }
      previousPaginationRequestKeyRef.current = paginationRequestKey;
    }, [paginationRequestKey, resetPagination]);
    // Gate the boundary on whether its cursor is still remembered — reset(),
    // an LRU eviction, or a query-key change (sort/filter/page size) can all
    // make a page that was genuinely visited unreachable again. `frontierPage`
    // is 1-indexed (matches the UI); `canReachPage` takes the same 0-indexed
    // convention as `requestParams`.
    const furthestPage = cursorPagination.current.canReachPage(frontierPage - 1)
      ? frontierPage
      : 0;

    const dataSource = useMemo(
      () => {
        inFlightPageLoads.current.clear();
        cursorPagination.current.reset();
        cursorQueryKeyRef.current = null;
        return {
          getRows: async (params) => {
            let requestCompleted = false;
            const finishRequest = (result) => {
              if (requestCompleted) return;
              requestCompleted = true;
              if (result) params.success(result);
              else params.fail();
            };
            let pageNumber = 0;
            let pageLoadRequestId = null;
            let pageLoadSucceeded = false;
            let pageLoadRowCount = 0;
            let requestGeneration = null;
            let counted = false;
            let continuationPending = false;
            try {
              if (!isGridApiLive(params.api)) return;
              activeListReadsRef.current += 1;
              counted = true;
              const { request } = params;

              const requestPageSize = request.endRow - request.startRow;
              pageNumber = Math.floor(request.startRow / requestPageSize);
              pageLoadRequestId = beginPageLoad(pageNumber);
              const sortParams = (request?.sortModel || []).map(
                ({ colId, sort }) => ({
                  column_id: colId,
                  direction: sort,
                }),
              );
              const backendFilters = toBackendFilters(filters);
              const queryKey = JSON.stringify({
                responseVersion: "capture-coverage-v1",
                projectId: projectId || null,
                filters: backendFilters,
                dateInterval: dateInterval || null,
                sort: sortParams,
                pageSize: requestPageSize,
                topic: topicParam,
                attributeKeys: requestedAttributeKeysKey,
              });
              if (cursorQueryKeyRef.current !== queryKey) {
                inFlightPageLoads.current.clear();
                cursorPagination.current.reset();
                cursorQueryKeyRef.current = queryKey;
              }
              requestGeneration = cursorPagination.current.generation();

              const buildParams = (page) =>
                cursorPagination.current.requestParams(page, {
                  // Omit project_id when null — backend treats absent
                  // project_id as org-scoped (used by the cross-project
                  // user detail page).
                  ...(projectId ? { project_id: projectId } : {}),
                  page_size: requestPageSize,
                  sort_params: JSON.stringify(sortParams),
                  filters: JSON.stringify(backendFilters),
                  ...(dateInterval && { interval: dateInterval }),
                  ...(topicParam && { topic: topicParam }),
                  ...getTraceAttributeRequestParamsFromKey(
                    requestedAttributeKeysKey,
                  ),
                });

              const generation = requestGeneration;
              const isCurrent = () =>
                cursorPagination.current.isCurrent(generation);
              const readPage = (number) => {
                const read = (signal) => readList(buildParams(number), signal);
                return shareInFlightListPage({
                  inFlight: inFlightPageLoads.current,
                  key: `${generation}:${number}`,
                  load: () =>
                    loadExactListPage({
                      ...LIST_PAGE,
                      pagination: cursorPagination.current,
                      pageNumber: number,
                      targetRowCount: requestPageSize,
                      loadResponse: read,
                      isCurrent,
                      nextResponse: (_cursor, signal) => read(signal),
                    }),
                });
              };
              // What an open session is walked through. It reads the next page
              // as this grid does, which then finds it here.
              const keepForWalk = (number, { rows, metadata, isLastPage }) => {
                const pagination = cursorPagination.current;
                const startRow = number * requestPageSize;
                const { exactTotal, totalAtLeast } = getListPagerState({
                  metadata,
                  startRow,
                  rowCount: rows.length,
                });
                const total = isLastPage ? startRow + rows.length : exactTotal;
                keepPage(
                  {
                    id: generation,
                    key: `${workspaceId}:${userIdForUserMode ?? ""}:${queryKey}`,
                    read: async (next) => {
                      activeListReadsRef.current += 1;
                      try {
                        const page = await readPage(next);
                        if (page.pending || !isCurrent()) {
                          throw new Error("The list is read anew");
                        }
                        failIfUnread(page);
                        keepForWalk(next, page);
                      } finally {
                        activeListReadsRef.current = Math.max(
                          0,
                          activeListReadsRef.current - 1,
                        );
                      }
                    },
                  },
                  {
                    page: number,
                    rows,
                    isLast: isLastPage,
                    total: total ?? totalAtLeast,
                    isAtLeast: total === null,
                    goesOn: {
                      rows:
                        pagination.bufferedVisiblePage(number + 1)?.rows ?? [],
                      params: pagination.canReachPage(number + 1)
                        ? buildParams(number + 1)
                        : null,
                    },
                  },
                );
              };

              const exactPage = await readPage(pageNumber);
              if (!isGridApiLive(params.api)) return;
              if (!cursorPagination.current.isCurrent(requestGeneration)) {
                return;
              }
              const results = exactPage.response;
              const res = results?.data?.result;
              const newCols = normalizeConfigKeys(res?.config);

              // Merge: preserve custom columns that the backend doesn't know about
              if (newCols) {
                // Canonical order, to restore default when leaving a saved view.
                if (canonicalOrderRef)
                  canonicalOrderRef.current = newCols.map((c) => c.id);
                const currentNonCustom = (columnsRef.current || []).filter(
                  (c) => c.groupBy !== "Custom Columns",
                );
                const existingCustom = (columnsRef.current || []).filter(
                  (c) => c.groupBy === "Custom Columns",
                );
                const pending = pendingCustomColumnsRef?.current || [];
                const existingIds = new Set(existingCustom.map((c) => c.id));
                const dedupedPending = pending.filter(
                  (c) => !existingIds.has(c.id),
                );
                const newIds = new Set(newCols.map((c) => c.id));
                const currentIdSet = new Set(currentNonCustom.map((c) => c.id));
                const idSetChanged =
                  newIds.size !== currentIdSet.size ||
                  [...newIds].some((id) => !currentIdSet.has(id));
                // Restored columns (saved view / localStorage) may predate the
                // backend's `sortable` flag; refresh them when it differs.
                const currentById = new Map(
                  currentNonCustom.map((c) => [c.id, c]),
                );
                const sortableChanged = newCols.some(
                  (c) => currentById.get(c.id)?.sortable !== c.sortable,
                );
                const refreshNonCustom = idSetChanged || sortableChanged;
                // hasPending ensures same-tab saved-view clicks still drain
                // queued customs even when backend cols match.
                const hasPending = dedupedPending.length > 0;
                if (refreshNonCustom || hasPending) {
                  const allCustom = [...existingCustom, ...dedupedPending];
                  if (pending.length > 0 && pendingCustomColumnsRef) {
                    pendingCustomColumnsRef.current = [];
                  }
                  const finalNonCustom = refreshNonCustom
                    ? mergeNonCustomColumns(
                        currentNonCustom,
                        newCols,
                        updateObjRef.current,
                      )
                    : currentNonCustom;
                  setColumns(
                    allCustom.length > 0
                      ? [...finalNonCustom, ...allCustom]
                      : finalNonCustom,
                  );
                }
              }

              // Read columnDefs from the ref so this filter always sees the
              // post-setColumns value, not the skeleton-headed default
              // captured when dataSource was first memoized. Without the ref,
              // every page-2+ scroll fetch wrote stale skeleton headers back
              // into filteredColumnDefs.
              const currentColumnDefs = columnDefsRef.current ?? columnDefs;
              const filteredColumns = currentColumnDefs.filter((column) => {
                // Grouped columns (e.g. Annotation Metrics) always visible
                if (column.children) return true;
                if (!column.field) return true;

                // On a saved view, the view's visibleColumns (carried in
                // updateObj) is the source of truth — ignore the backend's
                // per-project default so view-specific hides don't get
                // overwritten by the data-fetch response.
                if (isOnSavedViewRef.current) {
                  return updateObjRef.current?.[column.field] ?? true;
                }

                if (hiddenColumnsRef?.current?.has(column.field)) {
                  return false;
                }

                const columnConfig = (newCols || []).find(
                  (config) => config.id === column.field,
                );
                const backendVisible = columnConfig
                  ? columnConfig.isVisible
                  : true;

                const isDefaultColumn = Object.hasOwn(
                  initialVisibility,
                  column.field,
                );
                if (
                  !isDefaultColumn &&
                  !backendVisible &&
                  updateObjRef.current?.[column.field] === true
                ) {
                  return true;
                }
                return backendVisible;
              });

              setFilteredColumnDefs(filteredColumns);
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
              failIfUnread(exactPage);
              // Bind the actual successful request to its rows, not the route
              // project or a later filter/sort render. Never lose decorated IDs.
              const context = JSON.parse(
                JSON.stringify({
                  project_id: projectId || null,
                  workspace_id: workspaceId,
                  filters: backendFilters,
                  sort_params: sortParams,
                  cursor_mode:
                    !sortParams.length &&
                    Boolean(buildParams(pageNumber).cursor_mode),
                  ...(userIdForUserMode ? { user_id: userIdForUserMode } : {}),
                }),
              );
              rows.forEach((row) =>
                rowNavigationContexts.current.set(row, context),
              );
              keepForWalk(pageNumber, exactPage);

              const isLastPage = exactPage.isLastPage;
              // A terminal cursor is an exact exhaustion proof. Normalize an
              // older/stale lower-bound marker so the status bar and AG Grid
              // agree with `has_more: false` instead of showing a phantom ≥N.
              const totalMetadata =
                isLastPage && metadata?.has_more === false
                  ? {
                      ...metadata,
                      total_rows: request.startRow + rows.length,
                      total_rows_is_lower_bound: false,
                    }
                  : metadata;
              const totalState = getListTotalState(totalMetadata);
              params.api.totalRowCount = totalState.totalRowCount;
              params.api.totalRowCountLowerBound =
                totalState.totalRowCountLowerBound;
              params.api.totalRowCountIsLowerBound =
                totalState.totalRowCountIsLowerBound;
              useSessionsGridStore.setState(totalState);
              // The topic the server filtered to, for the bar above.
              if (pageNumber === 0)
                setTopicFilterMeta("sessions", topicParam ? metadata : null);
              // The page's rows' topics, in one lookup.
              loadPageTopics(
                topicColumnRef.current,
                { projectId: topicProjectId, list: "sessions" },
                rows,
              );

              const discoveredRowCount = publishPage({
                request,
                rows,
                isLastPage,
                metadata: totalMetadata,
              });

              finishRequest({
                rowData: rows,
                rowCount: discoveredRowCount,
              });
              pageLoadSucceeded = true;
              pageLoadRowCount = rows.length;
              setContinuationNotice(null);
              setReadError(null);
            } catch (error) {
              if (isExpectedRequestCancellation(error)) {
                return;
              }
              if (!isGridApiLive(params.api)) return;
              if (
                requestGeneration !== null &&
                !cursorPagination.current.isCurrent(requestGeneration)
              ) {
                return;
              }
              if (isListCursorContinuationLimitError(error)) {
                // Preserve the exact continuation checkpoint and any rows
                // already rendered. This bounded pause is neutral and only a
                // deliberate refresh/retry resumes the next exact segment.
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
              setContinuationNotice(null);
              const overBudget = isAttributeKeyBudgetError(error);
              const message = overBudget
                ? ATTRIBUTE_KEY_BUDGET_MESSAGE
                : "Session data could not be loaded. Please retry.";
              enqueueSnackbar(message, { variant: "error" });
              // AG Grid's no-rows overlay would present a failed read as an
              // exact empty result, and without it the grid shows loading
              // placeholders for good, also where the page had rows before.
              // So the error takes the grid's place on the page that failed.
              setReadError({
                key: paginationRequestKey,
                page: pageNumber + 1,
                message,
                canRetry: !overBudget,
              });
              finishRequest();
            } finally {
              // A promise settling alone does not release AG Grid's slot.
              if (!continuationPending) {
                finishRequest();
                endObserveListTimers(pageLoadSucceeded ? "ok" : "error");
              }
              if (counted) {
                activeListReadsRef.current = Math.max(
                  0,
                  activeListReadsRef.current - 1,
                );
              }
              finishPageLoad(pageLoadRequestId, {
                succeeded: pageLoadSucceeded,
                rowCount: pageLoadRowCount,
              });
            }
          },
          getRowId: ({ data }) => {
            return data.session_id;
          },
        };
      },
      // Semantic inputs are serialized above so referential-only parent
      // renders do not reset the cursor chain or the visible page.
      // eslint-disable-next-line react-hooks/exhaustive-deps
      [beginPageLoad, finishPageLoad, paginationRequestKey, publishPage],
    );

    const [finalColumnDefs, setFinalColumnDefs] = useState([]);
    const [isLoading, setIsLoading] = useState(true);

    useEffect(() => {
      setIsLoading(true);
      setFinalColumnDefs(filteredColumnDefs);
      setIsLoading(false);
    }, [filteredColumnDefs]);

    useEffect(() => {
      if (columnDefs.length > 0) {
        setIsLoading(true);
        const updatedColumns = columnDefs.filter((col) => {
          // Grouped columns (e.g. Annotation Metrics) don't have a field
          if (col.children) return true;
          // New columns not yet in updateObj default to visible
          return updateObj[col.field] ?? true;
        });
        setFinalColumnDefs(updatedColumns);
        setIsLoading(false);
      }
    }, [updateObj, columnDefs]);

    const [statusBar] = useState({
      statusPanels: [
        {
          statusPanel: TotalRowsStatusBar,
          align: "left",
        },
      ],
    });

    const onColumnMoved = useCallback(
      (params) => {
        if (!params.finished) return;
        if (!isGridApiLive(params.api)) return;
        // User drags only; programmatic moves would loop with the order re-apply.
        if (params.source !== "uiColumnMoved") return;

        const newOrder = params.api
          .getColumnState()
          .map((s) => s.colId)
          .filter((id) => id !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN);

        if (!columns || !Array.isArray(columns)) return;

        const byId = new Map(columns.map((c) => [c.id, c]));
        const reordered = newOrder.map((id) => byId.get(id)).filter(Boolean);
        const matched = new Set(newOrder);
        const unmatched = columns.filter((c) => !matched.has(c.id));
        const next = [...reordered, ...unmatched];

        const changed =
          next.length !== columns.length ||
          next.some((c, i) => c.id !== columns[i]?.id);
        if (changed) {
          onUserReorder?.();
          setColumns(next);
        }
      },
      [columns, setColumns, onUserReorder],
    );

    const onRowClicked = (event) => {
      if (!event.data) {
        return;
      }
      // A topic chip opens its topic, not the session.
      if (event.event?.target?.closest?.("[data-topic-chip]")) return;
      // As with any link: with Cmd or Ctrl it opens its own address beside.
      const rowProjectId = projectId || event.data.project_id;
      if ((event.event?.metaKey || event.event?.ctrlKey) && rowProjectId) {
        window.open(
          paths.dashboard.observeSession(rowProjectId, event.data.session_id),
          "_blank",
          "noopener",
        );
        return;
      }

      // The page stays alive beside the open session: a click counts also on
      // the row it was opened from, after somebody went on with Next.
      setCurrentRowData((was) => ({
        ...event.data,
        opened: (was?.opened ?? 0) + 1,
      }));
      setShownId(event.data.session_id);
      beginWalk(event.data.session_id);
      setNavigationContext(
        rowNavigationContexts.current.get(event.data) || null,
      );
      setOpen(true);
      trackEvent(Events.observeSessionidClicked);
    };
    // Enter on a cell opens its row, as a click does; on a control inside the
    // cell the key is the control's, and Space ticks the row.
    const onCellKeyDown = (event) => {
      if (event.event?.key !== "Enter" || fromControl(event)) return;
      onRowClicked(event);
    };

    return (
      <>
        {isLoading || finalColumnDefs === null ? (
          <LinearProgress />
        ) : (
          <Box
            className="ag-theme-quartz"
            sx={{
              paddingX: theme.spacing(2),
              paddingBottom: theme.spacing(1),
              flex: 1,
              display: "flex",
              flexDirection: "column",
              minHeight: 0,
              // Its row is marked, so that one sees where in the list it is.
              ...(open &&
                shownId && {
                  [`& .ag-row[row-id=${JSON.stringify(shownId)}]`]: {
                    backgroundColor: "action.selected",
                  },
                }),
            }}
          >
            <ListCursorContinuationNotice
              pending={Boolean(continuationNotice)}
              onContinue={continueCursorSearch}
            />
            {shownReadError && (
              <ErrorState
                role="alert"
                title="Couldn't load sessions"
                detail={shownReadError.message}
                onRetry={
                  shownReadError.canRetry
                    ? () => {
                        setReadError(null);
                        // A later page is asked for again where it is.
                        if (page > 1)
                          retryServerSideCursorLoad(gridApiRef?.current?.api);
                        else refreshGrid();
                      }
                    : undefined
                }
                sx={{ flex: 1 }}
              />
            )}
            <Box
              ref={gridElementRef}
              className={`ag-theme-quartz ${className} ${cellHeight && cellHeight !== "Short" ? "cell-wrap" : ""}`}
              style={{
                flex: 1,
                minHeight: 0,
                ...(shownReadError && { display: "none" }),
              }}
            >
              <AgGridReact
                key={`session-grid-${pageSize}`}
                ref={gridApiRef}
                context={{ onHideColumn }}
                columnDefs={finalColumnDefs}
                rowHeight={
                  userTraceRowHeightMapping[cellHeight]?.height ??
                  userTraceRowHeightMapping.Short.height
                }
                statusBar={statusBar}
                rowSelection={{ mode: "multiRow", enableClickSelection: false }}
                className={`clean-data-table${continuationNotice ? " ag-grid-cursor-paused" : ""}`}
                theme={agTheme}
                rowModelType="serverSide"
                serverSideDatasource={dataSource}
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
                // CursorGridPagination owns explicit navigation feedback.
                // Blocking AG Grid here prevents the target rows from painting
                // and creates a circular page-transition dependency.
                loading={false}
                suppressServerSideFullWidthLoadingRow={true}
                noRowsOverlayComponent={
                  continuationNotice ? () => null : SessionsNoRowsOverlay
                }
                serverSideInitialRowCount={pageSize}
                defaultColDef={defaultColDef}
                rowStyle={{ cursor: "pointer" }}
                onRowClicked={onRowClicked}
                onCellKeyDown={onCellKeyDown}
                onColumnMoved={onColumnMoved}
                onSortChanged={onSortChanged}
                onSelectionChanged={onSelectionChanged}
                getRowId={({ data }) => data.session_id}
                onFirstDataRendered={({ api }) => {
                  withLiveGridApi(api, (liveApi) => {
                    liveApi.setServerSideSelectionState({
                      selectAll: selectAll,
                      toggledNodes: toggledNodes,
                    });
                  });
                }}
                onModelUpdated={({ api }) => {
                  if (!selectAll && !toggledNodes?.length) {
                    withLiveGridApi(api, (liveApi) => liveApi.deselectAll());
                    return;
                  }
                }}
                onGridReady={onGridReady}
              />
            </Box>
            <CursorGridPagination
              disabled={isPageLoading || Boolean(continuationNotice)}
              loading={isPageLoading}
              page={page}
              pageSize={pageSize}
              endUnknown={endUnknown}
              furthestPage={furthestPage}
              hasMore={hasMore}
              provenNext={provenNext}
              rowCount={visibleRowCount}
              totalCount={exactTotal}
              totalAtLeast={totalAtLeast}
              onPageChange={goToPage}
              onPageSizeChange={changePageSize}
            />
            {currentRowData ? (
              <TracesDrawer
                open={open}
                onClose={handleDrawerClose}
                onShow={setShownId}
                // A user's list holds sessions of several projects.
                projectId={projectId || currentRowData.project_id}
                rowData={currentRowData}
                facts={currentFacts}
                topic={openedFromTopic}
                userIdForUserMode={userIdForUserMode}
                navigationContext={navigationContext}
                // A list belongs to the workspace it was read in.
                walk={
                  navigationContext?.workspace_id === workspaceId ? walk : null
                }
              />
            ) : null}
          </Box>
        )}
      </>
    );
  },
);

SessionGrid.displayName = "SessionGrid";

SessionGrid.propTypes = {
  updateObj: PropTypes.objectOf(PropTypes.bool).isRequired,
  columns: PropTypes.array,
  setColumns: PropTypes.func,
  onUserReorder: PropTypes.func,
  filters: PropTypes.array,
  onGridReady: PropTypes.func,
  projectId: PropTypes.string,
  cellHeight: PropTypes.string,
  onSelectionChanged: PropTypes.func,
  className: PropTypes.string,
  pendingCustomColumnsRef: PropTypes.object,
  canonicalOrderRef: PropTypes.object,
  isOnSavedView: PropTypes.bool,
  userIdForUserMode: PropTypes.string,
  // useObserveTopicColumn's answer: whether and how to show the Topic column.
  topicColumn: PropTypes.object,
  onHideColumn: PropTypes.func,
  hiddenColumnsRef: PropTypes.object,
};

export default SessionGrid;
