import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import { Box, Button, useTheme } from "@mui/material";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import "src/styles/clean-data-table.css";
import useUsersStore from "./Store/usersStore";
import { isUnsupportedUsersAttributeKey } from "./userAttributeFilter";
import { userDetailPath } from "./userDetailLink";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import {
  getUsersColumnConfig,
  userTraceRowHeightMapping,
  buildUsersRequestFilters,
} from "./common";
import { mergeCellStyle } from "../LLMTracing/common";
import { readQuery, endpoints } from "src/utils/axios";
import { useNavigate, useParams, useSearchParams } from "react-router";
import { useDebounce } from "src/hooks/use-debounce";
import PropTypes from "prop-types";
import ErrorState from "src/components/error-state";
import NoRowsOverlay from "src/sections/project-detail/CompareDrawer/NoRowsOverlay";
import { APP_CONSTANTS } from "src/utils/constants";
import {
  createListCursorPagination,
  isListCursorContinuationLimitError,
  LIST_CURSOR_CONTINUATION_NOTICE,
  LIST_CURSOR_MODES,
  loadExactListPage,
  retryServerSideCursorLoad,
  resumePendingListPage,
} from "../LLMTracing/listCursorPagination";
import {
  boundObserveListRow,
  compactObserveListResponse,
} from "../LLMTracing/observeListPayload";
import ListCursorContinuationNotice from "../LLMTracing/ListCursorContinuationNotice";
import {
  failServerSideGridRead,
  QUERY_FAILED_RETRY_MESSAGE,
} from "src/utils/queryReadState";
import { getListReadMessage } from "../LLMTracing/listTotalMetadata";
import {
  isUserGlobalSortSupported,
  sanitizeUserSortModel,
} from "./userSortContract";
import { isExpectedRequestCancellation } from "src/utils/cacheUtils";
import { isGridApiLive } from "src/utils/gridApi";
import {
  OBSERVE_GRID_MAX_BLOCKS_IN_CACHE,
  OBSERVE_GRID_MAX_CONCURRENT_REQUESTS,
} from "src/config/runtime_limits";
import {
  dispatchObservePageChanged,
  OBSERVE_LIST_REFRESH_EVENT,
} from "../observeEvents";
import { endObserveListTimers } from "../LLMTracing/observeActionTimers";
import {
  ATTRIBUTE_KEY_BUDGET_MESSAGE,
  getRequestedTraceAttributeKeys,
  isAttributeKeyBudgetError,
} from "../LLMTracing/traceAttributeRequest";

const getUsersGridThemeParams = (theme) => ({
  columnBorder: false,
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

const userRowIdentity = (row) => {
  const id = row?.end_user_id || row?.user_id || row?.id;
  return id ? `${row?.project_id || ""}:${id}` : null;
};

const UsersGrid = React.forwardRef(
  (
    {
      hasActiveFilter,
      setHasData,
      setIsLoading,
      setSearchState,
      cellHeight,
      onEditCustomColumns,
    },
    ref,
  ) => {
    const theme = useTheme();
    const gridThemeParams = useMemo(
      () => getUsersGridThemeParams(theme),
      [theme],
    );
    const agTheme = useAgThemeWith(gridThemeParams);
    const gridApiRef = useRef(null);
    const activeListReadsRef = useRef(new Set());
    const refreshPagesRef = useRef(null);
    const cursorPagination = useRef(
      createListCursorPagination({
        pageParam: "current_page_index",
        pageOffset: 0,
      }),
    );
    const hasActiveListReads = useCallback(
      () =>
        Array.from(activeListReadsRef.current).some(({ generation }) =>
          cursorPagination.current.isCurrent(generation),
        ),
      [],
    );
    const cursorQueryKeyRef = useRef(null);
    const [readError, setReadError] = useState(null);
    const [continuationNotice, setContinuationNoticeState] = useState(false);
    // Per generation: the largest row count published to AG Grid, and the
    // start rows of blocks paused at a continuation checkpoint.
    const gridBlocksRef = useRef({
      generation: null,
      rowCount: null,
      paused: new Set(),
    });
    const gridBlocksFor = useCallback((generation) => {
      if (gridBlocksRef.current.generation !== generation) {
        gridBlocksRef.current = {
          generation,
          rowCount: null,
          paused: new Set(),
        };
      }
      return gridBlocksRef.current;
    }, []);
    const hasPausedBlocks = useCallback(() => {
      const { generation, paused } = gridBlocksRef.current;
      return cursorPagination.current.isCurrent(generation) && paused.size > 0;
    }, []);
    const syncContinuationNotice = useCallback(() => {
      setContinuationNoticeState(hasPausedBlocks());
    }, [hasPausedBlocks]);
    const getGridLocaleText = useCallback(
      ({ key, defaultValue }) => {
        // AG Grid creates its failed-load renderer synchronously in
        // params.fail(), before React commits the banner. Read the paused
        // blocks directly so its copy matches that pause.
        if (
          hasPausedBlocks() &&
          (key === "loadingError" || key === "ariaSkeletonCellLoadingFailed")
        ) {
          return LIST_CURSOR_CONTINUATION_NOTICE;
        }
        return defaultValue;
      },
      [hasPausedBlocks],
    );
    const continueCursorSearch = useCallback(() => {
      const api = gridApiRef.current?.api;
      if (!hasPausedBlocks() || !isGridApiLive(api)) return;
      // Resume the earliest paused block. Its success removes it, so the next
      // Continue targets the next paused block.
      const startRow = Math.min(...gridBlocksRef.current.paused);
      // A retry only loads failed stubs in the rendered range. Bring the
      // paused block into view, even when a pagination page spans many blocks.
      const pageSize = api.paginationGetPageSize?.();
      if (pageSize > 0) {
        api.paginationGoToPage?.(Math.floor(startRow / pageSize));
      }
      api.ensureIndexVisible?.(startRow, "top");
      retryServerSideCursorLoad(api);
    }, [hasPausedBlocks]);
    const {
      setGridApi,
      searchQuery,
      selectedAll,
      selectedRowsData,
      setSelectedAll,
      setSelectedRowsData,
      clearSelection,
      columns,
      setColumns,
      filters,
    } = useUsersStore();

    const userFirstRef = useRef(true);

    const { observeId } = useParams();
    const updatedObserveId = observeId;
    // Without a project in the route this is the cross-project Users page:
    // rows from several projects share the grid, so each names its project.
    const includeProject = !observeId;
    const sortStorageKey = `ag-grid-sort-model-${updatedObserveId}`;
    const debouncedSearchQuery = useDebounce(searchQuery.trim(), 500);

    const validatedFilters = useMemo(
      () => buildUsersRequestFilters(filters),
      [filters],
    );

    const navigate = useNavigate();
    // Read at click time so onCellClicked keeps a stable identity.
    const [searchParams] = useSearchParams();
    const searchParamsRef = useRef(searchParams);
    searchParamsRef.current = searchParams;

    const refreshRows = useCallback(() => {
      const api = gridApiRef.current?.api;
      if (!isGridApiLive(api)) return;
      const pendingReads = Array.from(
        activeListReadsRef.current,
        (read) => read.settled,
      );
      cursorPagination.current.reset();
      const generation = cursorPagination.current.generation();
      refreshPagesRef.current = {
        generation,
        lastReachablePage: 0,
        deferredPages: new Set(),
      };
      gridBlocksFor(generation);
      syncContinuationNotice();
      const refresh = () => {
        if (
          !cursorPagination.current.isCurrent(generation) ||
          !isGridApiLive(api)
        ) {
          return;
        }
        api.paginationGoToFirstPage?.();
        api.refreshServerSide?.({ purge: false });
      };
      // AG Grid ignores refreshes of a block still loading. Let the obsolete
      // read call fail first so the cache can re-queue that block.
      if (pendingReads.length) {
        Promise.allSettled(pendingReads).then(refresh);
      } else {
        refresh();
      }
    }, [gridBlocksFor, syncContinuationNotice]);
    useImperativeHandle(ref, () => ({ refresh: refreshRows }), [refreshRows]);

    useEffect(() => {
      const autoRefresh = (event) => {
        if (event?.detail?.passive) return;
        const currentPage =
          Number(gridApiRef.current?.api?.paginationGetCurrentPage?.()) + 1;
        if (Number.isSafeInteger(currentPage) && currentPage > 1) {
          dispatchObservePageChanged(currentPage);
          return;
        }
        if (hasActiveListReads()) return;
        refreshRows();
      };
      window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, autoRefresh);
      return () =>
        window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, autoRefresh);
    }, [hasActiveListReads, refreshRows]);

    useEffect(() => {
      const initial = getUsersColumnConfig({ includeProject });

      const transformed = initial.map((col) => ({
        id: col.field,
        name: col.headerName || "",
        isVisible: col.hide === undefined ? true : !col.hide,
        groupBy: null,
        outputType: null,
      }));

      setColumns(transformed);
    }, [includeProject, setColumns]);

    const userColumnDefs = useMemo(() => {
      const baseConfig = getUsersColumnConfig({ includeProject });

      // If columns from store isn't ready, use baseConfig directly
      if (!columns || !Array.isArray(columns)) {
        return baseConfig.map((col) => ({
          ...col,
          colId: col.field,
          sortable: isUserGlobalSortSupported(col.field),
          hide: col.hide || false,
          lockVisible: false,
          minWidth: col?.minWidth ?? 120,
        }));
      }

      const buildColDef = (col) => {
        const originalCol = baseConfig.find((c) => c.field === col.id);

        // Custom (attribute-based) columns have no entry in baseConfig —
        // build a fallback col def that reads `data[col.id]`. Values for
        // these keys are not yet returned by getUsersList; see
        // plans/delegated-marinating-flame.md "Known limitation".
        if (!originalCol && col.groupBy === "Custom Columns") {
          return {
            headerName: col.name || col.id,
            field: col.id,
            colId: col.id,
            hide: !col.isVisible,
            lockVisible: false,
            sortable: false,
            minWidth: 160,
            flex: 1,
            valueGetter: (params) => params.data?.[col.id] ?? null,
            valueFormatter: (params) =>
              params.value === null || params.value === undefined
                ? "—"
                : String(params.value),
          };
        }

        return {
          ...originalCol,
          colId: col.id,
          sortable: isUserGlobalSortSupported(col.id),
          hide: !col.isVisible,
          lockVisible: false,
          minWidth: originalCol?.minWidth ?? 120,
        };
      };

      // Custom columns flat (ungrouped), in store order.
      const result = [];
      for (const c of columns) {
        if (c?.groupBy === "Custom Columns") {
          const colDef = buildColDef(c);
          result.push({
            ...colDef,
            minWidth: 200,
            flex: 1,
            cellStyle: mergeCellStyle(colDef, { paddingInline: 0 }),
          });
          continue;
        }
        result.push(buildColDef(c));
      }

      return result;
    }, [columns, includeProject]);

    const projectionKey = useMemo(() => {
      // Zustand starts with an empty list and is hydrated in an effect. AG Grid
      // may ask its initial datasource for rows before that effect-driven store
      // update is visible, so derive the first projection from the canonical
      // column config instead of explicitly requesting no metrics.
      const projectionColumns =
        Array.isArray(columns) && columns.length > 0
          ? columns
          : getUsersColumnConfig({ includeProject }).map((column) => ({
              id: column.field,
              isVisible: column.hide !== true,
              groupBy: null,
            }));
      const visible = projectionColumns.filter(
        (column) => column?.isVisible !== false,
      );
      return JSON.stringify({
        requestedColumns: visible
          .filter((column) => column?.groupBy !== "Custom Columns")
          .map((column) => column.id)
          .filter(Boolean)
          .sort(),
        attributeKeys: getRequestedTraceAttributeKeys(columns)
          .filter((key) => !isUnsupportedUsersAttributeKey(key))
          .sort(),
      });
    }, [columns, includeProject]);

    // Column order is display-only; the server projection is a set.
    const requestedProjection = useMemo(
      () => JSON.parse(projectionKey),
      [projectionKey],
    );

    const dataSource = useMemo(() => {
      cursorPagination.current.reset();
      cursorQueryKeyRef.current = null;

      return {
        getRows: async (params) => {
          let requestCompleted = false;
          let loadingOwner = null;
          const finishRequest = (result) => {
            if (requestCompleted) return;
            requestCompleted = true;
            try {
              if (result) params.success(result);
              else params.fail();
            } finally {
              if (loadingOwner) {
                activeListReadsRef.current.delete(loadingOwner);
                loadingOwner.release();
              }
            }
          };
          let pageNumber = 0;
          let requestGeneration = null;
          let continuationPending = false;
          let readFailed = false;
          try {
            if (!isGridApiLive(params.api)) return;
            loadingOwner = {
              generation: cursorPagination.current.generation(),
            };
            loadingOwner.settled = new Promise((resolve) => {
              loadingOwner.release = resolve;
            });
            activeListReadsRef.current.add(loadingOwner);
            setIsLoading(true);
            const { request } = params;
            const pageSize = request.endRow - request.startRow;
            pageNumber = Math.floor(request.startRow / pageSize);
            if (userFirstRef.current) {
              const savedSort = localStorage.getItem(sortStorageKey);
              if (savedSort) {
                let parsedSortModel = [];
                try {
                  parsedSortModel = JSON.parse(savedSort);
                } catch {
                  // A corrupt browser preference must not fail the data read.
                }
                const sortModel = sanitizeUserSortModel(parsedSortModel);
                if (sortModel.length > 0) {
                  localStorage.setItem(
                    sortStorageKey,
                    JSON.stringify(sortModel),
                  );
                } else {
                  localStorage.removeItem(sortStorageKey);
                }
                params.api.applyColumnState({
                  state: sortModel,
                  defaultState: { sort: null },
                });
              }
              userFirstRef.current = false;
            }
            const requestedSortModel = Array.isArray(request.sortModel)
              ? request.sortModel
              : [];
            const supportedSortModel =
              sanitizeUserSortModel(requestedSortModel);
            if (
              JSON.stringify(supportedSortModel) !==
              JSON.stringify(requestedSortModel)
            ) {
              // Saved AG Grid/view state may predate the exact Users sort
              // contract. Clear only unsupported sorts so the header never
              // claims an ordering the server did not execute.
              params.api.applyColumnState({
                state: supportedSortModel,
                defaultState: { sort: null },
              });
              if (supportedSortModel.length > 0) {
                localStorage.setItem(
                  sortStorageKey,
                  JSON.stringify(supportedSortModel),
                );
              } else {
                localStorage.removeItem(sortStorageKey);
              }
            }
            const sortParams =
              supportedSortModel.length > 0
                ? supportedSortModel.map(({ colId, sort }) => ({
                    column_id: colId,
                    direction: sort,
                  }))
                : [];
            const useCursorPagination = sortParams.length === 0;
            // Mirror the active sort into the store so the export button (in the
            // Observe header) can carry the same sort the grid is showing.
            useUsersStore.setState({ sortParams });
            const queryKey = JSON.stringify({
              projectId: updatedObserveId || null,
              search: debouncedSearchQuery || "",
              filters: validatedFilters,
              sort: sortParams,
              requestedColumns: requestedProjection.requestedColumns,
              attributeKeys: requestedProjection.attributeKeys,
              pageSize,
            });
            if (cursorQueryKeyRef.current !== queryKey) {
              cursorPagination.current.reset();
              // The bounded users cursor has one deterministic candidate order.
              // Explicit AG Grid sorts retain the existing numbered/exact path;
              // mixing a sort with an opaque cursor would change row order.
              if (!useCursorPagination) {
                cursorPagination.current.disableCursor();
              }
              cursorQueryKeyRef.current = queryKey;
            }
            requestGeneration = cursorPagination.current.generation();
            loadingOwner.generation = requestGeneration;
            const refreshPages = refreshPagesRef.current;
            const rebuildingPages =
              refreshPages?.generation === requestGeneration;
            if (
              rebuildingPages &&
              pageNumber > refreshPages.lastReachablePage
            ) {
              // The old cache can ask for a later block while its predecessor
              // is paused. Release the loader slot without sending a numbered
              // request or replacing the predecessor's error/Continue notice.
              refreshPages.deferredPages.add(pageNumber);
              return;
            }
            // A new generation starts without paused blocks. A paused block
            // stays paused until its own success: scheduling a retry doesn't
            // mean the grid requested it.
            const gridBlocks = gridBlocksFor(requestGeneration);
            syncContinuationNotice();
            params.api.hideOverlay();

            const buildBaseParams = () => ({
              // Omit project_id when there's no project context — the
              // backend handles project_id=null as org-scoped, used by
              // the cross-project users page at /dashboard/users.
              ...(updatedObserveId ? { project_id: updatedObserveId } : {}),
              sort_params: JSON.stringify(sortParams),
              search: debouncedSearchQuery?.length
                ? debouncedSearchQuery
                : null,
              page_size: pageSize,
              filters: JSON.stringify(validatedFilters),
              requested_columns: JSON.stringify(
                requestedProjection.requestedColumns,
              ),
              attribute_keys: JSON.stringify(requestedProjection.attributeKeys),
            });
            const buildParams = (page) =>
              cursorPagination.current.requestParams(page, buildBaseParams());

            let results;
            let exactPage = null;
            if (useCursorPagination) {
              exactPage = await loadExactListPage({
                pagination: cursorPagination.current,
                pageNumber,
                targetRowCount: pageSize,
                loadResponse: (signal) =>
                  readQuery(endpoints.project.getUsersList(), {
                    params: buildParams(pageNumber),
                    signal,
                  }),
                rowsFromResponse: (response) =>
                  (response?.data?.result?.table || []).map(
                    boundObserveListRow,
                  ),
                metadataFromResponse: (response) =>
                  response?.data?.result?.metadata ||
                  response?.data?.result ||
                  {},
                compactResponse: compactObserveListResponse,
                rowIdentity: userRowIdentity,
                isCurrent: () =>
                  cursorPagination.current.isCurrent(requestGeneration),
                nextResponse: (_cursor, signal) =>
                  readQuery(endpoints.project.getUsersList(), {
                    params: buildParams(pageNumber),
                    signal,
                  }),
              });
              results = exactPage.response;
            } else {
              results = await readQuery(endpoints.project.getUsersList(), {
                params: buildParams(pageNumber),
                signal: cursorPagination.current.cancellationSignal(),
              });
            }
            if (!isGridApiLive(params.api)) return;
            if (!cursorPagination.current.isCurrent(requestGeneration)) {
              return;
            }

            const res = results?.data?.result || {};
            const userData = exactPage?.rows || res?.table || [];
            if (
              useCursorPagination &&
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
            const listReadMessage = getListReadMessage({
              result: {
                table: userData,
                metadata: exactPage?.metadata || res,
              },
            });
            if (listReadMessage) throw new Error(listReadMessage);

            const hasResults = userData.length > 0;
            if (pageNumber === 0) setHasData(hasResults);
            else if (hasResults) setHasData(true);

            const reportedTotal = Number(res?.total_count);
            const total =
              Number.isFinite(reportedTotal) && reportedTotal >= 0
                ? Math.floor(reportedTotal)
                : request.startRow + userData.length;
            const isLastPage = useCursorPagination
              ? exactPage.isLastPage
              : Number.isFinite(reportedTotal) && reportedTotal >= 0
                ? request.startRow + userData.length >= total
                : userData.length < pageSize;
            const countIsLowerBound =
              res?.count_is_lower_bound === true ||
              res?.total_count_is_lower_bound === true;
            const exactTotal = countIsLowerBound ? null : total;
            const lowerBoundTotal = countIsLowerBound ? total : null;
            // AG Grid drops every block at or beyond a published rowCount. A
            // revisited earlier block must not shrink this generation's count,
            // or it would drop later loaded and paused blocks. Only a last
            // page publishes an exact, possibly smaller count.
            const gridRowCount = isLastPage
              ? request.startRow + userData.length
              : Math.max(
                  gridBlocks.rowCount ?? 0,
                  useCursorPagination &&
                    cursorPagination.current.mode() === LIST_CURSOR_MODES.CURSOR
                    ? request.endRow + 1
                    : Math.max(total, request.endRow + 1),
                );
            gridBlocks.rowCount = gridRowCount;
            gridBlocks.paused.delete(request.startRow);
            gridBlocks.paused.forEach((startRow) => {
              if (startRow >= gridRowCount) gridBlocks.paused.delete(startRow);
            });
            syncContinuationNotice();

            setReadError(null);

            if (pageNumber === 0 && !hasResults) {
              params.api.showNoRowsOverlay();
            } else {
              params.api.hideOverlay();
            }

            if (pageNumber === 0) {
              if (debouncedSearchQuery === "") {
                if (hasActiveFilter) {
                  setSearchState("searching");
                } else {
                  setSearchState(hasResults ? "idle" : "empty");
                }
              } else {
                setSearchState("searching");
              }
            }

            // Merge new total into AG Grid's context
            const existingContext = params.api.getGridOption("context") || {};
            params.api.setGridOption("context", {
              ...existingContext,
              totalRowCount: exactTotal,
              totalRowCountLowerBound: lowerBoundTotal,
              totalRowCountIsLowerBound: countIsLowerBound,
            });

            // Clear selection only after an exact, successful first-page empty
            // result. A failed or stale page must preserve the current grid.
            if (
              pageNumber === 0 &&
              isLastPage &&
              !countIsLowerBound &&
              userData.length === 0
            ) {
              clearSelection();
            }

            finishRequest({
              rowData: userData,
              rowCount: gridRowCount,
            });
            if (
              rebuildingPages &&
              cursorPagination.current.isCurrent(requestGeneration) &&
              pageNumber === refreshPages.lastReachablePage
            ) {
              const numbered =
                cursorPagination.current.mode() === LIST_CURSOR_MODES.NUMBERED;
              const nextPage = pageNumber + 1;
              // Cursor mode reports only one row beyond this block. The grid
              // discards every more distant stub when it applies rowCount.
              const retryDeferred = numbered
                ? refreshPages.deferredPages.size > 0
                : refreshPages.deferredPages.has(nextPage);
              refreshPages.deferredPages.clear();
              if (!isLastPage) {
                refreshPages.lastReachablePage = numbered ? Infinity : nextPage;
                if (retryDeferred) retryServerSideCursorLoad(params.api);
              }
            }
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
              // Keep existing rows and the exact signed checkpoint. The user
              // can explicitly retry without seeing a false empty or error
              // state, and the client never drains an unbounded cursor chain.
              // A paused first page has not established whether this query
              // has users, so a previous query's confirmed-empty result must
              // not bring the empty screen back over the Continue search
              // control.
              if (pageNumber === 0) setHasData(null);
              setReadError(null);
              gridBlocksFor(requestGeneration).paused.add(
                params.request.startRow,
              );
              syncContinuationNotice();
              finishRequest();
              return;
            }
            if (
              cursorPagination.current.canRecoverFromContinuationError(
                pageNumber,
                error,
              )
            ) {
              cursorPagination.current.disableCursor();
              setReadError(null);
              finishRequest();
              params.api?.refreshServerSide?.({ purge: true });
              return;
            }
            if (requestGeneration !== null) {
              // This block failed outright; it's no longer a paused block.
              gridBlocksFor(requestGeneration).paused.delete(
                params.request.startRow,
              );
              syncContinuationNotice();
            }
            setReadError(
              isAttributeKeyBudgetError(error)
                ? {
                    detail: ATTRIBUTE_KEY_BUDGET_MESSAGE,
                    kind: "attribute_key_budget",
                  }
                : { detail: QUERY_FAILED_RETRY_MESSAGE, kind: "query" },
            );
            readFailed = true;
            setSearchState("error");
            failServerSideGridRead({ ...params, fail: finishRequest });
          } finally {
            // AG Grid releases its shared loader slot only via a callback,
            // even when the obsolete cache ignores the result. A scheduled
            // continuation owns completion until its resume callback runs.
            if (!continuationPending) {
              finishRequest();
              endObserveListTimers(readFailed ? "error" : "ok");
            }
            if (loadingOwner) {
              // Obsolete reads cannot release loading during a filter handoff,
              // and callbacks that never acquired ownership cannot release it.
              if (
                cursorPagination.current.isCurrent(loadingOwner.generation) &&
                !continuationPending &&
                !hasActiveListReads()
              ) {
                setIsLoading(false);
              }
            }
          }
        },
      };
    }, [
      updatedObserveId,
      debouncedSearchQuery,
      validatedFilters,
      clearSelection,
      setHasData,
      setIsLoading,
      setSearchState,
      gridBlocksFor,
      syncContinuationNotice,
      hasActiveListReads,
      hasActiveFilter,
      sortStorageKey,
      requestedProjection,
    ]);

    const defaultColDef = useMemo(
      () => ({
        lockVisible: true,
        filter: false,
        resizable: true,
        suppressHeaderMenuButton: true,
        suppressHeaderContextMenu: true,
        cellStyle: {
          padding: "0px 20px",
          fontSize: "11px",
          height: "100%",
          display: "flex",
          alignItems: "center",
        },
      }),
      [],
    );

    const onCellClicked = useCallback(
      (event) => {
        const colId = event?.colDef?.colId;
        if (colId === "actions") return;
        if (colId === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN) {
          const selected = event.node.isSelected();
          event.node.setSelected(!selected);
          return;
        }

        const userId = event.data?.user_id;
        if (!userId) return;

        // All user-detail navigation goes through the cross-project page.
        // It accepts a single user id and shows that user's traces +
        // sessions across every project in the org.
        navigate(userDetailPath(userId, "sessions", searchParamsRef.current));
      },
      [navigate],
    );

    const onColumnHeaderClicked = useCallback(
      (event) => {
        if (event.column.colId !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN)
          return;

        const api = event.api;
        if (!isGridApiLive(api)) return;
        if (selectedAll) {
          api.deselectAll();
          clearSelection();
        } else {
          api.selectAll();
          setSelectedAll(true);
        }
      },
      [selectedAll, setSelectedAll, clearSelection],
    );

    const onSelectionChanged = useCallback(() => {
      if (!gridApiRef.current) return;

      const api = gridApiRef.current.api;
      if (!isGridApiLive(api)) return;
      const selectedNodes = api.getSelectedNodes();
      const selectedData = selectedNodes.map((node) => node.data);

      const total = api.getGridOption("context")?.totalRowCount || 0;
      setSelectedRowsData(selectedData);
      setSelectedAll(selectedData.length === total && total > 0);
    }, [setSelectedAll, setSelectedRowsData]);

    const onGridReady = useCallback(
      (params) => {
        if (!isGridApiLive(params.api)) return;
        gridApiRef.current = params;
        setGridApi(params.api); // Store the grid API reference

        // Initial sync of selection state
        if (selectedRowsData.length > 0) {
          params.api.forEachNode((node) => {
            const isSelected = selectedRowsData.some(
              (row) => row.id === node.data.id,
            );
            node.setSelected(isSelected);
          });
        }
      },
      [selectedRowsData, setGridApi],
    );

    const containerStyle = useMemo(
      () => ({
        flexGrow: 1,
        height: "100%",
        display: "flex",
        flexDirection: "column",
      }),
      [],
    );

    const gridWrapperStyle = useMemo(
      () => ({
        paddingBottom: theme.spacing(1),
        flex: 1,
        width: "100%",
        overflow: "auto",
        minWidth: 0,
      }),
      [theme],
    );
    const fullHeightStyle = useMemo(
      () => ({
        height: "100%",
        "& .ag-cell:not([col-id='ag-Grid-SelectionColumn'])": {
          display: "flex",
          alignItems: "center",
          padding: 0,
        },
        "& .ag-cell:not([col-id='ag-Grid-SelectionColumn']) .ag-cell-wrapper": {
          display: "flex",
          alignItems: "center",
          height: "100%",
          width: "100%",
          flex: 1,
        },
        "& .ag-cell[col-id='ag-Grid-SelectionColumn']": {
          display: "flex",
          alignItems: "center",
        },
      }),
      [],
    );
    const onColumnMoved = useCallback(
      (params) => {
        if (!params.finished) return;
        if (!isGridApiLive(params.api)) return;
        // User drags only; programmatic moves would feed back into setColumns.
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
        if (changed) setColumns(next);
      },
      [columns, setColumns],
    );

    const onSortChanged = (params) => {
      if (!isGridApiLive(params.api)) return;
      const requestedSortModel = params.api
        .getColumnState()
        .filter((col) => col.sort != null)
        .map((col) => ({
          colId: col.colId,
          sort: col.sort,
        }));
      const sortModel = sanitizeUserSortModel(requestedSortModel);

      if (sortModel.length !== requestedSortModel.length) {
        params.api.applyColumnState({
          state: sortModel,
          defaultState: { sort: null },
        });
      }

      if (sortModel.length > 0) {
        localStorage.setItem(sortStorageKey, JSON.stringify(sortModel));
      } else {
        localStorage.removeItem(sortStorageKey);
      }
    };
    const showErrorState = Boolean(readError && !continuationNotice);
    const retryUsersRead = useCallback(() => {
      setReadError(null);
      const api = gridApiRef.current?.api;
      if (isGridApiLive(api)) {
        api.refreshServerSide?.({ purge: true });
      }
    }, []);
    const activeGridWrapperStyle = useMemo(
      () =>
        showErrorState
          ? { ...gridWrapperStyle, display: "none" }
          : gridWrapperStyle,
      [gridWrapperStyle, showErrorState],
    );

    return (
      <Box sx={containerStyle}>
        <ListCursorContinuationNotice
          pending={continuationNotice}
          onContinue={continueCursorSearch}
        />
        {showErrorState && (
          <ErrorState
            role="alert"
            title="Couldn't load users"
            detail={readError.detail}
            onRetry={
              readError.kind === "attribute_key_budget"
                ? undefined
                : retryUsersRead
            }
            action={
              readError.kind === "attribute_key_budget" && onEditCustomColumns ? (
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
          className={`ag-theme-quartz ${cellHeight && cellHeight !== "Short" ? "cell-wrap" : ""}`}
          sx={activeGridWrapperStyle}
        >
          <Box className="ag-theme-quartz" sx={fullHeightStyle}>
            <AgGridReact
              className={`clean-data-table${continuationNotice ? " ag-grid-cursor-paused" : ""}${showErrorState ? " ag-grid-read-error" : ""}`}
              ref={(params) => {
                gridApiRef.current = params;
              }}
              onSortChanged={onSortChanged}
              onColumnMoved={onColumnMoved}
              columnDefs={userColumnDefs}
              serverSideDatasource={dataSource}
              getLocaleText={getGridLocaleText}
              getRowId={({ data }) => userRowIdentity(data)}
              headerHeight={32}
              rowHeight={userTraceRowHeightMapping[cellHeight]?.height ?? 40}
              theme={agTheme}
              rowSelection={{ mode: "multiRow", enableClickSelection: false }}
              pagination={true}
              paginationPageSize={25}
              rowModelType="serverSide"
              cacheBlockSize={25}
              maxBlocksInCache={OBSERVE_GRID_MAX_BLOCKS_IN_CACHE}
              maxConcurrentDatasourceRequests={
                OBSERVE_GRID_MAX_CONCURRENT_REQUESTS
              }
              paginationPageSizeSelector={[10, 25, 50, 100]}
              defaultColDef={defaultColDef}
              onColumnHeaderClicked={onColumnHeaderClicked}
              rowStyle={{ cursor: "pointer" }}
              suppressAutoSize={true}
              suppressServerSideFullWidthLoadingRow={true}
              serverSideInitialRowCount={5}
              animateRows={true}
              getMainMenuItems={(params) =>
                params.defaultItems.filter((item) => item !== "columnChooser")
              }
              onCellClicked={onCellClicked}
              onRowSelected={onSelectionChanged}
              onGridReady={onGridReady}
              onPaginationChanged={({ api }) => {
                const page = Number(api?.paginationGetCurrentPage?.()) + 1;
                if (Number.isSafeInteger(page) && page > 1) {
                  dispatchObservePageChanged(page);
                }
              }}
              noRowsOverlayComponent={() =>
                continuationNotice || showErrorState
                  ? null
                  : NoRowsOverlay(
                      <span>No active users for current filters</span>,
                    )
              }
            />
          </Box>
        </Box>
      </Box>
    );
  },
);

UsersGrid.displayName = "UsersGrid";

UsersGrid.propTypes = {
  hasActiveFilter: PropTypes.bool,
  setHasData: PropTypes.func,
  setIsLoading: PropTypes.func,
  setSearchState: PropTypes.func,
  cellHeight: PropTypes.string,
  onEditCustomColumns: PropTypes.func,
};

export default React.memo(UsersGrid);
