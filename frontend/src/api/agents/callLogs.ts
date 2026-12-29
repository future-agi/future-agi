import { useQuery, type QueryClient } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import {
  isListCursorContinuationLimitError,
  listContinuationParams,
  loadExactListPage,
  type createListCursorPagination,
} from "src/utils/listCursorPagination";
import axios, { endpoints, readQuery } from "src/utils/axios";
import { callLogKeys } from "./agentKeys";

type Params = Record<string, unknown>;
type Row = Record<string, unknown>;

interface CallLogsPayload extends Params {
  result?: Params;
  results?: Row[];
  data?: Row[];
  calls?: Row[];
}

interface CallLogsResponse {
  data?: CallLogsPayload;
}

type CursorPagination = ReturnType<typeof createListCursorPagination>;

export interface CallLogsRequest {
  module: string;
  id?: string | null;
  version?: string | null;
  page: number;
  pageLimit: number;
  params?: Params;
  paginationParams?: Params;
  paginationRevision?: number;
  cursorPagination?: CursorPagination;
  paginationGeneration?: number | null;
}

const isProject = ({ module }: CallLogsRequest) => module === "project";

const canReadCallLogs = (request: CallLogsRequest) =>
  isProject(request) ? !!request.id : !!request.id && !!request.version;

const callLogsKey = (request: CallLogsRequest) => {
  const { module, id, version, page, pageLimit, params } = request;
  return isProject(request)
    ? callLogKeys.projectPage(
        module,
        id,
        pageLimit,
        params,
        page,
        request.paginationRevision ?? 0,
      )
    : callLogKeys.versionPage(module, id, version, pageLimit, params, page);
};

const resultOf = (response?: CallLogsResponse): CallLogsPayload =>
  response?.data?.result || response?.data || {};

const rowsOf = (response?: CallLogsResponse) => {
  const result = resultOf(response);
  return result.results || result.data || result.calls || [];
};

// Reads on until the page is full or the project's calls end, then hands the
// page back in the shape of a single response.
async function fetchExactProjectPage(
  url: string,
  cursorPagination: CursorPagination,
  { page, pageLimit, params, paginationGeneration }: CallLogsRequest,
  signal: AbortSignal,
) {
  const baseParams = { page_size: pageLimit, ...params };
  const exactPage = await loadExactListPage({
    pagination: cursorPagination,
    pageNumber: page - 1,
    targetRowCount: pageLimit,
    cancellationSignal: signal,
    loadResponse: (requestSignal: AbortSignal) =>
      readQuery(url, {
        params: cursorPagination.requestParams(page - 1, baseParams),
        signal: requestSignal,
      }),
    nextResponse: (cursor: string, requestSignal: AbortSignal) =>
      readQuery(url, {
        params: listContinuationParams(baseParams, cursor),
        signal: requestSignal,
      }),
    rowsFromResponse: rowsOf,
    metadataFromResponse: resultOf,
    rowIdentity: (row?: Row) =>
      row?.call_id || row?.id || row?.trace_id || null,
    isCurrent: () => cursorPagination.isCurrent(paginationGeneration),
  });
  const response: CallLogsResponse = exactPage.response || {};
  const payload = response.data || {};
  const merged = {
    ...resultOf(response),
    results: exactPage.rows,
    __exactPage: {
      pending: exactPage.pending,
      stale: exactPage.stale,
      isLastPage: exactPage.isLastPage,
      canPrefetch: exactPage.canPrefetch,
    },
  };
  return {
    ...response,
    data: payload.result ? { ...payload, ...merged, result: merged } : merged,
  };
}

function fetchCallLogsPage(
  request: CallLogsRequest,
  signal: AbortSignal,
): Promise<CallLogsResponse> {
  const { id, version, page, pageLimit, params, paginationParams } = request;
  const url: string = isProject(request)
    ? endpoints.project.getCallLogs
    : endpoints.agentDefinitions.getCallLogs(id, version);
  if (isProject(request) && request.cursorPagination) {
    return fetchExactProjectPage(
      url,
      request.cursorPagination,
      request,
      signal,
    );
  }
  return readQuery(url, {
    params: paginationParams
      ? { ...params, ...paginationParams }
      : { page, page_size: pageLimit, ...params },
    signal,
  });
}

export function useCallLogs({
  enabled = true,
  ...request
}: CallLogsRequest & { enabled?: boolean }) {
  const queryKey = callLogsKey(request);
  const { data, isLoading, error } = useQuery({
    queryKey: callLogsKey(request),
    queryFn: ({ signal }) => fetchCallLogsPage(request, signal),
    enabled: canReadCallLogs(request) && enabled,
    select: (response) => response?.data,
    // CallLogsGrid owns a concise retry/empty state. Never let a failed
    // ClickHouse-backed list request reach the global raw-error snackbar.
    meta: { errorHandled: true },
    ...(isProject(request)
      ? {
          // Exact project cursors are single-use client state. Do not replay a
          // visible page on focus, remount, reconnect, or automatic retry;
          // CallLogsGrid explicitly refreshes from a new page-one generation.
          staleTime: Infinity,
          refetchOnWindowFocus: false,
          refetchOnMount: false,
          refetchOnReconnect: false,
          retry: false,
        }
      : {
          retry: (failureCount: number, queryError: unknown) =>
            !isListCursorContinuationLimitError(queryError) && failureCount < 1,
        }),
  });
  return { queryKey, data, isLoading, error };
}

export function prefetchCallLogs(
  queryClient: QueryClient,
  request: CallLogsRequest,
) {
  if (!canReadCallLogs(request)) return;
  queryClient.prefetchQuery({
    queryKey: callLogsKey(request),
    queryFn: ({ signal }) => fetchCallLogsPage(request, signal),
    // A speculative next-page failure must stay silent; the foreground read
    // renders the normal retry state if the user advances to that page.
    meta: { errorHandled: true },
  });
}

export function useCallExecutionDetail(
  callExecutionId?: string | null,
  enabled = false,
) {
  return useQuery({
    queryKey: callLogKeys.callExecution(callExecutionId),
    queryFn: ({ signal }) =>
      axios.get(endpoints.runTests.callExecutionDetail(callExecutionId), {
        signal,
      }),
    enabled: !!callExecutionId && enabled,
    select: (response) => response?.data,
    staleTime: 5 * 60 * 1000,
    meta: { errorHandled: true },
  });
}

// Pass the project the call was opened from whenever it is known: the same
// trace id can exist in several projects.
export function useVoiceCallDetail(
  traceId?: string | null,
  {
    enabled = false,
    projectId,
    expectedSpanId,
  }: {
    enabled?: boolean;
    projectId?: string | null;
    expectedSpanId?: string | null;
  } = {},
) {
  return useQuery({
    queryKey: callLogKeys.voiceCall(traceId, projectId, expectedSpanId),
    queryFn: ({ signal }) =>
      axios.get(endpoints.project.getVoiceCallDetail, {
        params: {
          trace_id: traceId,
          ...(projectId ? { project_id: projectId } : {}),
          ...(expectedSpanId ? { expected_span_id: expectedSpanId } : {}),
        },
        signal,
      }),
    enabled: !!traceId && enabled,
    select: (response) => response?.data?.result,
    staleTime: 5 * 60 * 1000,
    meta: { errorHandled: true },
  });
}

interface ObservabilityProvider {
  enabled?: boolean;
  provider?: string;
  last_fetch_error?: { status_code?: number | string } | null;
  sync_health?: { last_error_code?: string | null } | null;
}

// The provider a project's calls are fetched from, or null when none is on.
export function useProjectCallProvider(projectId?: string | null) {
  return useQuery({
    queryKey: callLogKeys.projectProvider(projectId),
    queryFn: ({ signal }) =>
      axios.get<{ result?: { providers?: ObservabilityProvider[] } }>(
        apiPath("/tracer/observability-provider/"),
        { params: { project_id: projectId }, signal },
      ),
    select: (response) =>
      (response?.data?.result?.providers || []).find(
        (candidate) => candidate?.enabled,
      ) || null,
    enabled: Boolean(projectId),
    staleTime: 60 * 1000,
    // Read only while the list is empty, so polling surfaces a key the
    // provider rejects after the page was opened.
    refetchInterval: 60 * 1000,
    retry: false,
    meta: { errorHandled: true },
  });
}
