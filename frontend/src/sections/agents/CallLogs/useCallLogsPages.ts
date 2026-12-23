import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { callLogKeys } from "src/api/agents/agentKeys";
import { prefetchCallLogs, useCallLogs } from "src/api/agents/callLogs";
import { OBSERVE_LIST_DEFAULT_PAGE_SIZE } from "src/config/runtime_limits";
import {
  createListCursorPagination,
  isListCursorContinuationLimitError,
  isListCursorProtocolError,
} from "src/sections/projects/LLMTracing/listCursorPagination";
import {
  getListPagerState,
  hasBufferedOverflowPage,
  pagerMetadataEquals,
  pickPagerMetadata,
} from "src/sections/projects/LLMTracing/listPagerState";
import { dispatchObservePageChanged } from "src/sections/projects/observeEvents";
import {
  getQueryReadMessage,
  getQueryReadState,
} from "src/utils/queryReadState";

type CallRow = Record<string, unknown>;
type CallLogsData = NonNullable<ReturnType<typeof useCallLogs>["data"]>;

interface ExactPage {
  pending?: boolean;
  isLastPage?: boolean;
  canPrefetch?: boolean;
}

type PagerMetadata = ReturnType<typeof pickPagerMetadata>;
type PagerState = ReturnType<typeof getListPagerState>;

const pagerStateFor = (
  metadata: PagerMetadata,
  page: number,
  pageLimit: number,
  rowCount: number,
) =>
  // Its `metadata = null` default types the field as null alone.
  (
    getListPagerState as (read: {
      metadata: PagerMetadata | null;
      startRow: number;
      rowCount: number;
    }) => PagerState
  )({ metadata, startRow: (page - 1) * pageLimit, rowCount });

const NO_MORE_PAGES = { hasMore: false, provenNext: false };

const LOADING_ROWS: CallRow[] = Array.from({ length: 10 }, (_, index) => ({
  id: index,
  call_summary: "",
  customer_number: "",
  duration_seconds: "",
  overall_score: "",
  status: "",
}));

const exactPageOf = (data?: CallLogsData) =>
  (data?.__exactPage || data?.result?.__exactPage || null) as ExactPage | null;

interface CallLogsPagesOptions {
  module: string;
  id?: string;
  versionId?: string;
  params: Record<string, unknown>;
  enabled: boolean;
  onPageLoaded?: (data: CallLogsData) => void;
}

// Reads a page of calls at a time: a project's through its signed cursor
// chain, an agent version's by page number.
export function useCallLogsPages({
  module,
  id,
  versionId,
  params,
  enabled,
  onPageLoaded,
}: CallLogsPagesOptions) {
  const queryClient = useQueryClient();
  const isProject = module === "project";
  const [page, setPage] = useState(1);
  const [pageLimit, setPageLimit] = useState<number>(
    OBSERVE_LIST_DEFAULT_PAGE_SIZE,
  );
  const [pagerState, setPagerState] = useState(NO_MORE_PAGES);
  const [cursorTransportRevision, advanceCursorTransport] = useState(0);
  const cursorPagination = useRef(
    createListCursorPagination({ pageParam: "page", pageOffset: 1 }),
  );
  const cursorQuerySignature = JSON.stringify({
    id,
    module,
    versionId,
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
  const lastUsableRowsRef = useRef<CallRow[]>([]);
  const retainedRefreshRowsRef = useRef<CallRow[]>([]);
  const preserveRowsDuringRefreshRef = useRef(false);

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

  const refreshRows = useCallback(
    ({ preserveRows = false } = {}) => {
      if (isProject) {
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
        if (!preserveRowsDuringRefreshRef.current) setPagerState(NO_MORE_PAGES);
        advanceCursorTransport((revision) => revision + 1);
        return true;
      }
      queryClient.invalidateQueries({
        queryKey: callLogKeys.lists(module, id),
      });
      return true;
    },
    [id, isProject, module, queryClient],
  );

  const autoRefreshRows = useCallback(() => {
    if (!enabled) return false;
    if (isProject && page > 1) {
      dispatchObservePageChanged(page);
      return false;
    }
    return refreshRows({ preserveRows: true });
  }, [enabled, isProject, page, refreshRows]);

  const bufferedPage = isProject
    ? cursorPagination.current.bufferedVisiblePage(page - 1)
    : null;
  const paginationRequest = isProject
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
    id,
    version: versionId,
    page,
    pageLimit,
    params,
    paginationParams: paginationRequest.params,
    paginationRevision: cursorTransportRevision,
    cursorPagination: isProject ? cursorPagination.current : undefined,
    paginationGeneration: paginationRequest.generation,
    enabled,
  });
  const exactPage = exactPageOf(data);
  useEffect(() => {
    if (data) onPageLoaded?.(data);
  }, [data, onPageLoaded]);

  const hasBufferedSameGenerationError =
    isProject &&
    Boolean(error) &&
    cursorPagination.current.isCurrent(paginationRequest.generation) &&
    Boolean(bufferedPage) &&
    !isListCursorProtocolError(error);
  const cursorContinuationPaused =
    isProject &&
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
  const responseRows: CallRow[] = useMemo(() => {
    if (
      isListCursorContinuationLimitError(error) ||
      hasBufferedSameGenerationError
    ) {
      return bufferedPage?.rows || [];
    }
    const results = data?.results;
    return Array.isArray(results) ? results : [];
  }, [bufferedPage, data, error, hasBufferedSameGenerationError]);
  const nextCursor = data?.next_cursor;
  const hasCursorContinuation =
    isProject &&
    (exactPage
      ? exactPage.pending === true || exactPage.isLastPage === false
      : data?.has_more === true &&
        typeof nextCursor === "string" &&
        nextCursor.length > 0);
  const readMessage: string | null =
    cursorContinuationPaused ||
    responseRows.length > 0 ||
    readState === "sampled" ||
    hasCursorContinuation
      ? null
      : getQueryReadMessage(readState);
  const isUsableListRead =
    !error &&
    (readState === "complete" ||
      responseRows.length > 0 ||
      hasCursorContinuation);
  const hasRetainedRefreshRows =
    preserveRowsDuringRefreshRef.current &&
    retainedRefreshRowsRef.current.length > 0 &&
    (isLoading || Boolean(error));
  const showLoadingSkeletons = isLoading && !hasRetainedRefreshRows;
  // A settled, complete read of a live project grid that found no calls and
  // has nothing more to read: the only state that looks up the provider.
  const isProjectEmpty =
    isProject &&
    enabled &&
    Boolean(data) &&
    !error &&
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
      !isProject ||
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
    isProject,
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
  // that rebuild `data` (the grid's test mocks do): the pager effect
  // below depends on it, and a fresh object per render would refire it
  // forever.
  const pagerMetadataRef = useRef<PagerMetadata | null>(null);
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
          : NO_MORE_PAGES,
      );
      return;
    }
    const { hasMore, provenNext } = pagerStateFor(
      pagerMetadata,
      page,
      pageLimit,
      responseRows.length,
    );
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

  // The pager is a controlled surface: every explicit navigation drops the
  // rows kept for a refresh and tells the page it moved.
  const changePage = useCallback(
    (value: number) => {
      if (value === page) return;
      preserveRowsDuringRefreshRef.current = false;
      retainedRefreshRowsRef.current = [];
      if (isProject) dispatchObservePageChanged(value);
      setPage(value);
    },
    [isProject, page],
  );

  const changePageSize = useCallback((size: number) => {
    preserveRowsDuringRefreshRef.current = false;
    retainedRefreshRowsRef.current = [];
    cursorPagination.current.reset();
    setPage(1);
    setPageLimit(size);
  }, []);

  const rows = useMemo(() => {
    if (hasRetainedRefreshRows) return retainedRefreshRowsRef.current;
    return showLoadingSkeletons ? LOADING_ROWS : responseRows;
  }, [hasRetainedRefreshRows, responseRows, showLoadingSkeletons]);

  // Numbered agent-definition pages are safe to prefetch. Project pages use
  // a mutable, forward-only signed cursor chain; speculative reads can be
  // replayed by React Query when they become visible, racing the same chain
  // and multiplying expensive list calls.
  useEffect(() => {
    // Decided from this page's own read: pagerState still describes the
    // previous page for a render after a page change, and trusting it here
    // asks for a page past the end.
    const currentPageProvesNext = pagerStateFor(
      pagerMetadata,
      page,
      pageLimit,
      responseRows.length,
    ).provenNext;
    if (
      !isProject &&
      isUsableListRead &&
      responseRows.length > 0 &&
      currentPageProvesNext &&
      (!exactPage || exactPage.canPrefetch)
    ) {
      prefetchCallLogs(queryClient, {
        module,
        id,
        version: versionId,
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
    isProject,
    id,
    versionId,
    pageLimit,
    exactPage,
    isUsableListRead,
    responseRows.length,
  ]);

  return {
    data,
    queryKey,
    rows,
    isLoading,
    showLoadingSkeletons,
    readMessage,
    isProjectEmpty,
    cursorContinuationPaused,
    continueCursorSearch,
    page,
    pageLimit,
    provenNext: pagerState.provenNext,
    pagination: {
      disabled: isLoading || !isUsableListRead,
      loading: isLoading,
      page: isUsableListRead ? page : 1,
      pageSize: pageLimit,
      hasMore: pagerState.hasMore,
      provenNext: pagerState.provenNext,
      rowCount: isUsableListRead && !isLoading ? responseRows.length : null,
      totalCount: isUsableListRead
        ? pagerStateFor(pagerMetadata, page, pageLimit, responseRows.length)
            .exactTotal
        : null,
      onPageChange: changePage,
      onPageSizeChange: changePageSize,
    },
    refreshRows,
    autoRefreshRows,
  };
}
