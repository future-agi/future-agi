import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { cohortCacheParams } from "./liveCohort";
import { apiPath } from "src/api/contracts/api-surface";
import { topicsKeys } from "../api/topicsKeys";
import { errorStatus } from "../api/configApi";
import {
  REFRESH_POLL_MS,
  REFRESH_POLLS,
  readNewer,
  refreshPoll,
} from "../api/refreshing";

// Resolve the generated templates only inside a request. A server without
// the rollout must never break the report-backed Topics screen on import.
const reads = {
  overview: () => apiPath("/tracer/topics/overview/"),
  measures: () => apiPath("/tracer/topics/measures/"),
  changes: () => apiPath("/tracer/topics/changes/"),
  pricing: () => apiPath("/tracer/topics/pricing/"),
  map: () => apiPath("/tracer/topics/map/"),
  split: () => apiPath("/tracer/topics/split/"),
  suggestions: () => apiPath("/tracer/topics/split/suggest/"),
  explore: (view) => apiPath("/tracer/topics/explore/{view}/", { view }),
  simulations: () => apiPath("/tracer/topics/simulations/"),
};

const terminal = new Set([400, 401, 402, 403, 404, 409, 422, 429]);
// The explore states that drew a view. Any other answer (could not draw,
// still sorting) is stale at once, so opening the view again reads it again
// instead of showing the old answer.
const DRAWN = ["ok", "weak"];
// How often the Topics list reads again while a topic sorts in.
export const SORTING_POLL_MS = 4000;
// How many times it reads again before a sort that never finishes stops
// being polled (about four minutes).
const SORTING_POLLS = 60;

/**
 * How often a read polls while a topic just added sorts its last 30 days
 * in: the Topics list reads again every few seconds until none is sorting
 * (as the backfill polls the config), so its row turns into counts, or
 * "Couldn't sort", without a reload. False otherwise.
 */
export function sortingPoll(kind, state) {
  if (kind !== "overview" || state?.error) return false;
  const sorting = (state?.data?.topics ?? []).some((topic) => topic?.sorting);
  return sorting && (state?.dataUpdateCount ?? 0) < SORTING_POLLS
    ? SORTING_POLL_MS
    : false;
}

// How often a map being drawn, or drawn again, is asked for, and how many
// times at most (about two minutes).
export const MAP_POLL_MS = REFRESH_POLL_MS;
const MAP_POLLS = REFRESH_POLLS;

/**
 * How often a map read polls: while its grouping sorts or its first layout
 * is made, and while the server says it answered with its last build and is
 * making the next (`meta.refreshing`), so the newer map comes without a
 * reload. False otherwise.
 */
export function mapPoll(state) {
  const meta = state?.data?.meta;
  const drawing =
    meta?.state === "sorting" ||
    (meta?.state === "no_layout" && meta?.layout_queued) ||
    meta?.refreshing === true;
  return drawing && !state?.error && (state?.dataUpdateCount ?? 0) < MAP_POLLS
    ? MAP_POLL_MS
    : false;
}

const QUIET = { upgradeRefusalHandled: true };

export async function readLiveTopics(
  kind,
  parameters,
  signal,
  requestOptions = {},
) {
  const { view, ...params } = parameters;
  const url = reads[kind](view);
  const writeShape = kind === "split" || kind === "suggestions";
  const response = writeShape
    ? await axios.post(url, params, { signal, ...requestOptions })
    : await axios.get(url, {
        signal,
        params: {
          ...params,
          filters: params.filters?.length
            ? JSON.stringify(params.filters)
            : undefined,
        },
        ...requestOptions,
      });
  const result = response?.data?.result;
  if (!result || typeof result !== "object")
    throw new Error("Topics returned no result.");
  return result;
}

// How long a read started ahead is kept with no page on it yet.
const PREFETCH_KEEP_MS = 30_000;

/** The key a live read is kept under (`useLiveRead`, `prefetchLiveRead`). */
export const liveReadKey = (kind, params) => [
  ...topicsKeys.all,
  params.project_id,
  kind,
  cohortCacheParams(params),
];

/**
 * Starts a live read before the page that shows it mounts, on its own key,
 * so the page finds it under way or done. Kept a while with no page on it
 * (a map read is dropped at once otherwise).
 */
export function prefetchLiveRead(client, kind, params, requestOptions = QUIET) {
  if (!client || !params?.project_id) return undefined;
  return client.prefetchQuery({
    // requestOptions only tunes Axios handling (e.g. upgradeRefusalHandled),
    // never the response shape, so prefetches share the page's cache key.
    // eslint-disable-next-line @tanstack/query/exhaustive-deps
    queryKey: liveReadKey(kind, params),
    queryFn: ({ signal }) =>
      readLiveTopics(kind, params, signal, requestOptions),
    gcTime: PREFETCH_KEEP_MS,
    meta: { errorHandled: true },
  });
}

// No placeholder data here. After a project, scope, or lens switch, old
// aggregates are not evidence for the newly selected scope.
export function useLiveRead(kind, params, enabled = true, requestOptions = {}) {
  const { project_id: project } = params;
  const client = useQueryClient();
  const queryKey = liveReadKey(kind, params);
  // The dashboard clock already advances active windows. Poll only while the server computes a newer answer for this exact scope.
  const staticRead = ["measures", "pricing"].includes(kind);
  return useQuery({
    // requestOptions only tunes Axios handling (e.g. upgradeRefusalHandled),
    // never the response shape, so callers share one cached query key.
    // eslint-disable-next-line @tanstack/query/exhaustive-deps
    queryKey,
    queryFn: ({ signal }) =>
      readNewer(
        () => readLiveTopics(kind, params, signal, requestOptions),
        client,
        queryKey,
        signal,
      ),
    enabled: Boolean(enabled && project),
    staleTime: (query) => {
      if (staticRead) return 60_000;
      const drawn = DRAWN.includes(query.state.data?.state);
      return kind === "explore" && !drawn ? 0 : 15_000;
    },
    gcTime: params.filters?.length || kind === "map" ? 0 : 120_000,
    // A map that could not be drawn says so at once, with Refresh: one
    // build is the slow part, and asking again would only double the wait.
    retry: (n, error) =>
      kind !== "map" && n < 1 && !terminal.has(errorStatus(error)),
    refetchInterval: (query) => {
      if (staticRead || query.state.error) return false;
      if (kind === "map") return mapPoll(query.state);
      return sortingPoll(kind, query.state) || refreshPoll(query.state);
    },
    meta: { errorHandled: true },
  });
}
