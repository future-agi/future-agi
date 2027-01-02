import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { cohortCacheParams } from "../live/liveCohort";
import { apiPath } from "src/api/contracts/api-surface";
import { useTopicsRefetchInterval } from "../useTopicsRefetchInterval";
import { readNewer, refreshPoll } from "./refreshing";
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

// The page's first read (E10 with part=head): its header and number strip
// only, so they show while the whole page reads.
export const HEAD_PART = "head";
// The head is read only for a topic an earlier read (the Topics list) says
// holds at least this many units, and with no filters: measured on the
// demo data, it shows a big topic's strip sooner, while on a small topic
// the whole page is as quick and a second read only adds to it.
export const HEAD_MIN_UNITS = 20000;

/** Whether an earlier read of the project knows the topic as big. */
export function bigTopic(client, projectId, topicId) {
  if (!client || !projectId || !topicId) return false;
  const reads = client.getQueriesData({ queryKey: ["topics", projectId] });
  return reads.some(([, data]) => {
    const found =
      data?.topic?.id === topicId
        ? data.topic
        : Array.isArray(data?.topics)
          ? data.topics.find((item) => item?.id === topicId)
          : null;
    return Number(found?.sessions) >= HEAD_MIN_UNITS;
  });
}

/**
 * E10: the topic page's whole read, or with `part` "head" its header and
 * number strip (the result says `partial`).
 */
export async function fetchTopicDetail(
  projectId,
  topicId,
  params,
  signal,
  part = null,
  requestOptions = {},
) {
  const response = await axios.get(
    apiPath("/tracer/topics/{topic_id}/", { topic_id: topicId }),
    {
      params: topicParams(projectId, params, part ? { part } : {}),
      signal,
      ...requestOptions,
    },
  );
  return result(response) ?? null;
}

const pageKey = (projectId, topicId, params) =>
  topicsKeys.topic(projectId, topicId, cohortCacheParams(params));
const headKey = (projectId, topicId, params) => [
  ...pageKey(projectId, topicId, params),
  HEAD_PART,
];

// How often the topic page reads again while its topic sorts in, and how
// many times before a sort that never finishes stops being polled: the
// Topics list's own pace (liveApi SORTING_POLL_MS, about four minutes).
export const DETAIL_SORTING_POLL_MS = 4000;
const DETAIL_SORTING_POLLS = 60;

/**
 * The topic page's refetchInterval. While its topic sorts in (just added,
 * or split into parts still sorting) the page reads again as the Topics
 * list does, so a split's "keeps its place" note, or the sorting card,
 * gives way to what the list shows once it finishes, without a reload.
 * While the server builds a newer page than the one it answered with
 * (`refreshing`), it reads again until that one is in. Otherwise `fallback`,
 * the project's auto refresh.
 */
export function detailPoll(state, fallback) {
  const topic = state?.data?.topic;
  const sorting =
    Boolean(topic?.sorting) || (topic?.chips ?? []).includes("sorting");
  const polls = state?.dataUpdateCount ?? 0;
  const due = sorting && !state?.error && polls < DETAIL_SORTING_POLLS;
  if (due) return DETAIL_SORTING_POLL_MS;
  return refreshPoll(state) || fallback;
}

/**
 * The live topic page (E10). `opts = {start, end, compare, filters,
 * measure, enabled}`; off without a project or topic.
 *
 * The header and the number strip are read first, beside the whole page
 * (part=head): until the whole page has read, the result carries the head's
 * data with `partial` true and `isLoading` false, so the page draws its
 * header and strip while the sections below wait.
 */
export function useTopicDetail(projectId, topicId, opts = {}) {
  const { enabled = true, ...rest } = opts ?? {};
  const params = scopeOf(rest);
  const on = Boolean(projectId && topicId) && enabled !== false;
  const client = useQueryClient();
  const headFirst =
    !params.filters.length && bigTopic(client, projectId, topicId);
  const refetchInterval = useTopicsRefetchInterval(projectId);
  const forget = params.filters.length ? { gcTime: 0 } : {};
  // The early read (prefetchTopicDetail) already found no such topic: the
  // page shows its not-found state from that answer rather than asking
  // again when it mounts, which no retry could change.
  const key = pageKey(projectId, topicId, params);
  const gone = topicErrorStatus(client.getQueryState(key)?.error) === 404;
  const page = useQuery({
    queryKey: key,
    ...forget,
    queryFn: ({ signal }) =>
      readNewer(
        () => fetchTopicDetail(projectId, topicId, params, signal),
        client,
        key,
        signal,
      ),
    enabled: on,
    retryOnMount: !gone,
    refetchInterval: (query) => detailPoll(query.state, refetchInterval),
    retry: topicRetry,
    meta: { errorHandled: true },
  });
  const head = useQuery({
    queryKey: headKey(projectId, topicId, params),
    ...forget,
    queryFn: ({ signal }) =>
      fetchTopicDetail(projectId, topicId, params, signal, HEAD_PART),
    // Only for a big topic, while the whole page has not read.
    enabled: on && headFirst && page.data === undefined,
    retry: topicRetry,
    meta: { errorHandled: true },
  });
  if (page.data !== undefined || head.data == null) return page;
  return { ...page, data: head.data, isLoading: false, partial: true };
}

/**
 * Starts the topic page's reads (E10, its head and the whole page) before
 * the page mounts, on the keys useTopicDetail reads, so the page finds them
 * under way instead of waiting for the project's Topics settings first.
 * `opts` as useTopicDetail's.
 */
export function prefetchTopicDetail(client, projectId, topicId, opts = {}) {
  if (!client || !projectId || !topicId) return undefined;
  const params = scopeOf(opts);
  const read = (queryKey, part) =>
    client.prefetchQuery({
      queryKey,
      queryFn: ({ signal }) =>
        fetchTopicDetail(projectId, topicId, params, signal, part, {
          upgradeRefusalHandled: true,
        }),
      retry: topicRetry,
      meta: { errorHandled: true },
    });
  const headFirst =
    !params.filters.length && bigTopic(client, projectId, topicId);
  return Promise.all([
    headFirst ? read(headKey(projectId, topicId, params), HEAD_PART) : null,
    read(pageKey(projectId, topicId, params), null),
  ]);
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
