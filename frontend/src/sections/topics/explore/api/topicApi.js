import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { cohortCacheParams } from "../live/liveCohort";
import { apiPath } from "src/api/contracts/api-surface";
import { useTopicsRefetchInterval } from "../useTopicsRefetchInterval";
import { topicsKeys } from "./topicsKeys";

// M06 · A live topic's page: E10 (the page), E10b (one "Which groups" card
// for a picked attribute) and E10u (the topic's unit ids, for Ask and New
// report). Each apiPath call takes its literal template inside the request,
// so a path the generated contract doesn't list yet fails the read, never
// the render.

// A refusal that a retry won't change: no licence, no access, gone, off.
const NOT_RETRIED = new Set([402, 403, 404, 409]);
export const MAX_RETRIES = 2;
export const UNITS_LIMIT = 5000;
const UNITS_STALE_MS = 5 * 60 * 1000;

const result = (response) => response?.data?.result;

/** The HTTP status of a failed request (the axios customError or raw). */
export function topicErrorStatus(error) {
  const value = Number(error?.statusCode ?? error?.response?.status);
  return Number.isFinite(value) && value > 0 ? value : null;
}

/** React Query's retry: never on 402/403/404/409, else up to twice. */
export const topicRetry = (failures, error) =>
  !NOT_RETRIED.has(topicErrorStatus(error)) && failures < MAX_RETRIES;

const isNil = (value) => value === null || value === undefined || value === "";

/**
 * The query string: the project, the set values (nullish dropped) and the
 * hub filters as JSON.
 */
export function topicParams(projectId, params = {}, extra = {}) {
  const { filters, ...rest } = { ...params, ...extra };
  const out = { project_id: projectId };
  Object.entries(rest).forEach(([key, value]) => {
    if (!isNil(value)) out[key] = value;
  });
  out.filters = JSON.stringify(filters ?? []);
  return out;
}

// The page's scope, as the key and the request carry it. `lens` is the
// address's: a topic of another lens answers 404 before anything is read.
const scopeOf = ({ start, end, compare, filters, measure, lens } = {}) => ({
  start: start ?? null,
  end: end ?? null,
  compare: compare ?? null,
  measure: measure ?? null,
  filters: filters ?? [],
  ...(lens ? { lens } : {}),
});

/** E10: the topic page's whole read. */
export async function fetchTopicDetail(projectId, topicId, params, signal) {
  const response = await axios.get(
    apiPath("/tracer/topics/{topic_id}/", { topic_id: topicId }),
    { params: topicParams(projectId, params), signal },
  );
  return result(response) ?? null;
}

/**
 * The live topic page (E10). `opts = {start, end, compare, filters,
 * measure, enabled}`; off without a project or topic.
 */
export function useTopicDetail(projectId, topicId, opts = {}) {
  const { enabled = true, ...rest } = opts ?? {};
  const params = scopeOf(rest);
  const refetchInterval = useTopicsRefetchInterval(projectId);
  return useQuery({
    queryKey: topicsKeys.topic(projectId, topicId, cohortCacheParams(params)),
    ...(params.filters.length ? { gcTime: 0 } : {}),
    queryFn: ({ signal }) =>
      fetchTopicDetail(projectId, topicId, params, signal),
    enabled: Boolean(projectId && topicId) && enabled !== false,
    refetchInterval,
    retry: topicRetry,
    meta: { errorHandled: true },
  });
}

/**
 * Starts the topic page's read (E10) before the page mounts, on the key
 * useTopicDetail reads, so the page finds it under way instead of waiting
 * for the project's Topics settings first. `opts` as useTopicDetail's.
 */
export function prefetchTopicDetail(client, projectId, topicId, opts = {}) {
  if (!client || !projectId || !topicId) return undefined;
  const params = scopeOf(opts);
  return client.prefetchQuery({
    queryKey: topicsKeys.topic(projectId, topicId, cohortCacheParams(params)),
    queryFn: ({ signal }) =>
      fetchTopicDetail(projectId, topicId, params, signal),
    retry: topicRetry,
    meta: { errorHandled: true },
  });
}

/** E10b: one card; `property` travels as JSON. */
export async function fetchTopicConcentration(
  projectId,
  topicId,
  { property, kind, start, end, filters, measure } = {},
  signal,
) {
  const response = await axios.get(
    apiPath("/tracer/topics/{topic_id}/concentration/", { topic_id: topicId }),
    {
      params: topicParams(
        projectId,
        { start, end, measure, filters },
        { property: JSON.stringify(property ?? {}), kind },
      ),
      signal,
    },
  );
  return result(response)?.card ?? null;
}

export const topicConcentrationKey = (projectId, topicId, params) => [
  ...topicsKeys.topic(projectId, topicId, scopeOf(params)),
  "concentration",
  params?.property?.key ?? null,
  params?.kind ?? "measure",
];

/**
 * One "Which groups" card for a picked attribute (E10b): `{property, kind,
 * start, end, filters, measure}`. Off without a property.
 */
export function useTopicConcentration(projectId, topicId, params = {}) {
  return useQuery({
    queryKey: topicConcentrationKey(projectId, topicId, params),
    queryFn: ({ signal }) =>
      fetchTopicConcentration(projectId, topicId, params, signal),
    enabled: Boolean(projectId && topicId && params?.property?.key),
    retry: topicRetry,
    staleTime: 60 * 1000,
    meta: { errorHandled: true },
  });
}

/**
 * E10u: `{unit, unit_ids, truncated}`, the topic's unit ids in the window,
 * newest first.
 */
export async function fetchTopicUnits(
  projectId,
  topicId,
  { start, end, filters, limit = UNITS_LIMIT } = {},
  signal,
) {
  const response = await axios.get(
    apiPath("/tracer/topics/{topic_id}/units/", { topic_id: topicId }),
    {
      params: topicParams(projectId, { start, end, filters }, { limit }),
      signal,
    },
  );
  return (
    result(response) ?? { unit: "sessions", unit_ids: [], truncated: false }
  );
}

/** The same read as a query, kept fresh for 5 minutes. */
export function useTopicUnits(projectId, topicId, params = {}, options = {}) {
  const { start, end, filters, limit = UNITS_LIMIT } = params ?? {};
  const enabled = options?.enabled ?? true;
  return useQuery({
    queryKey: [
      ...topicsKeys.topic(projectId, topicId, scopeOf({ start, end, filters })),
      "units",
      limit,
    ],
    queryFn: ({ signal }) =>
      fetchTopicUnits(
        projectId,
        topicId,
        { start, end, filters, limit },
        signal,
      ),
    enabled: Boolean(projectId && topicId) && enabled !== false,
    staleTime: UNITS_STALE_MS,
    retry: topicRetry,
    meta: { errorHandled: true },
  });
}
