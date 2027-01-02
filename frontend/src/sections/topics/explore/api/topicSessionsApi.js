import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { cohortCacheParams } from "../live/liveCohort";
import { apiPath } from "src/api/contracts/api-surface";
import { useTopicsRefetchInterval } from "../useTopicsRefetchInterval";
import { invalidateTopics, topicsKeys } from "./topicsKeys";

// M07: a topic's units (E11), one unit's transcript (E12) and the topic's
// root cause (E13). Every apiPath call sits inside its fetch, with a literal
// template, because the generated surface lists these paths only after
// wiring. Errors are the axios customError {statusCode, code, message}.

const NOT_RETRIED = new Set([400, 402, 403, 404, 409, 429]);

const result = (response) => response?.data?.result ?? null;

/** The HTTP status of a failed request, or null. */
export function errorStatus(error) {
  const value = Number(error?.statusCode ?? error?.response?.status);
  return Number.isFinite(value) && value > 0 ? value : null;
}

/** The server's code for a refused request (topics_off, needs_sorting…). */
export const errorCode = (error) =>
  error?.code ?? error?.response?.data?.code ?? null;

/** The server's message for a refused request, else `fallback`. */
export function errorMessage(error, fallback) {
  const body = error?.response?.data ?? error ?? {};
  const message = body?.message ?? body?.detail ?? body?.result;
  return typeof message === "string" && message.trim() ? message : fallback;
}

const retryUnlessRefused = (count, error) =>
  !NOT_RETRIED.has(errorStatus(error)) && count < 2;

const filled = (value) => value !== null && value !== undefined && value !== "";

/**
 * E11's query parameters: the hub's window and filters (as a JSON string),
 * the kind, and the paging. Empty values are left out.
 */
export function sessionsParams(pid, opts = {}) {
  const params = { project_id: pid, kind: opts.kind ?? "all" };
  [
    "start",
    "end",
    "sub_topic_id",
    "outcome",
    "cursor",
    "page_size",
    "limit",
    "offset",
  ]
    .filter((key) => filled(opts[key]))
    .forEach((key) => {
      params[key] = opts[key];
    });
  // Switches are sent only when they are on.
  ["ended_badly", "words", "outcomes"]
    .filter((key) => opts[key])
    .forEach((key) => {
      params[key] = true;
    });
  if (Array.isArray(opts.filters) && opts.filters.length) {
    params.filters = JSON.stringify(opts.filters);
  }
  return params;
}

/** GET /tracer/topics/{topic_id}/sessions/: the result. */
export async function fetchTopicSessions(pid, topicId, params, signal) {
  const response = await axios.get(
    apiPath("/tracer/topics/{topic_id}/sessions/", { topic_id: topicId }),
    { params: sessionsParams(pid, params), signal },
  );
  return result(response);
}

/** GET /tracer/topics/transcript/: the result. */
export async function fetchTranscript(pid, unitId, lens, signal) {
  const response = await axios.get(apiPath("/tracer/topics/transcript/"), {
    params: { project_id: pid, unit_id: unitId, lens: lens || "want" },
    signal,
  });
  return result(response);
}

/** POST /tracer/topics/{topic_id}/root-cause/: the result. */
export async function postRootCause({ projectId, topicId, refresh = false }) {
  const response = await axios.post(
    apiPath("/tracer/topics/{topic_id}/root-cause/", { topic_id: topicId }),
    { project_id: projectId, refresh: Boolean(refresh) },
  );
  return result(response);
}

/**
 * One read of E11, as React Query takes it: `{total, rows, next_cursor,
 * daily}`. `opts` holds `kind` (examples | all | ended_badly | ids),
 * `start`, `end`, `filters`, `sub_topic_id`, `outcome`, `cursor`,
 * `page_size`, `offset`, `ended_badly`, `words` and `enabled`.
 */
export function topicSessionsQuery(pid, topicId, opts = {}) {
  const { enabled = true, ...rest } = opts ?? {};
  const params = sessionsParams(pid, rest);
  delete params.project_id;
  return {
    queryKey: topicsKeys.sessions(
      pid,
      topicId,
      cohortCacheParams(params, rest.filters),
    ),
    ...(rest.filters?.length ? { gcTime: 0 } : {}),
    queryFn: ({ signal }) => fetchTopicSessions(pid, topicId, rest, signal),
    enabled: Boolean(pid && topicId) && enabled !== false,
    staleTime: 30_000,
    retry: retryUnlessRefused,
    meta: { errorHandled: true },
  };
}

/**
 * E11 for a topic (topicSessionsQuery). `refetch: false` stops the hub's
 * refresh, so rows someone is reading don't swap under them.
 */
export function useTopicSessions(pid, topicId, opts = {}) {
  const refetchInterval = useTopicsRefetchInterval(pid);
  const { refetch = true, ...rest } = opts ?? {};
  return useQuery({
    ...topicSessionsQuery(pid, topicId, rest),
    refetchInterval: refetch ? refetchInterval : false,
  });
}

/** One read of E12, as React Query takes it. */
export const transcriptQuery = (pid, unitId, lens) => ({
  queryKey: topicsKeys.transcript(pid, unitId, lens || "want"),
  queryFn: ({ signal }) => fetchTranscript(pid, unitId, lens, signal),
  staleTime: 60_000,
  retry: retryUnlessRefused,
  meta: { errorHandled: true },
});

// Outside of Insights nobody asked for a reading: an edition or a plan without
// it is not told to upgrade, the screen just has none.
export const QUIET = { upgradeRefusalHandled: true };

/** GET /tracer/topics/transcript/ without the words: what a conversation's
 * reading found, what people say of it, and the traces of the turns those
 * name; with `everyTrace` those of all its turns. */
export async function fetchReading(
  pid,
  unitId,
  lens,
  { signal, everyTrace = false } = {},
) {
  const response = await axios.get(apiPath("/tracer/topics/transcript/"), {
    params: {
      project_id: pid,
      unit_id: unitId,
      lens: lens || "want",
      words: false,
      ...(everyTrace ? { all_traces: true } : {}),
    },
    signal,
    ...QUIET,
  });
  return result(response);
}

/** A conversation's reading, as React Query takes it. Its key begins like the
 * transcript's, so what refreshes that refreshes this. It is kept while one
 * goes to others and comes back: then it stands there at once. */
export const readingQuery = (pid, unitId, lens) => ({
  queryKey: [...topicsKeys.transcript(pid, unitId, lens || "want"), "reading"],
  queryFn: ({ signal }) => fetchReading(pid, unitId, lens, { signal }),
  staleTime: 60_000,
  gcTime: 30 * 60_000,
  retry: retryUnlessRefused,
  refetchOnWindowFocus: false,
  meta: { errorHandled: true },
});

/** Every trace of a conversation in the order its reading counts them:
 * `[{turn, trace_id}]`. Read when somebody asks for it. */
export const tracesQuery = (pid, unitId) => ({
  queryKey: [...topicsKeys.transcript(pid, unitId, "want"), "traces"],
  queryFn: async ({ signal }) => {
    const all = await fetchReading(pid, unitId, "want", {
      signal,
      everyTrace: true,
    });
    return all?.exchanges ?? [];
  },
  staleTime: 60_000,
  retry: retryUnlessRefused,
  meta: { errorHandled: true },
});

/** E12 for one unit; a 404 (no longer available) is not retried. */
export function useTranscript(pid, unitId, lens, { enabled = true } = {}) {
  return useQuery({
    ...transcriptQuery(pid, unitId, lens),
    enabled: Boolean(pid && unitId) && enabled !== false,
  });
}

/**
 * E13: `mutateAsync({projectId, topicId, refresh})` reads why the topic
 * ends badly. Every view of the project's topics is refreshed after it.
 */
export function useRootCause() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: postRootCause,
    onSuccess: (_, variables) =>
      invalidateTopics(queryClient, variables?.projectId),
    meta: { errorHandled: true },
  });
}
