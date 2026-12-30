import { useMemo } from "react";
import {
  keepPreviousData,
  useInfiniteQuery,
  useQuery,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { readEnvelope } from "./runs";

// Runs uploaded from outside the app (the SDK, the CLI, a file): the server
// keeps them as experiment runs of the dataset with `task_kind` "external".
// The experiments list (experiments/v2/list/) holds experiments only, and an
// uploaded run usually belongs to none.
const UPLOADED = "external";
const LIST_PAGE = 100;
export const UPLOADED_RUN_RESULTS_PAGE = 25;
const OPEN_STATUSES = new Set(["draft", "queued", "running"]);
const OPEN_POLL_MS = 10_000;

const uploadedOf = (data) =>
  (data?.pages ?? [])
    .flatMap((page) => page.runs ?? [])
    .filter((run) => run?.task_kind === UPLOADED);

/**
 * The dataset's uploaded runs, newest first:
 * GET /model-hub/datasets/{id}/experiment-runs/.
 */
export function useUploadedRuns(datasetId) {
  const query = useInfiniteQuery({
    queryKey: ["develop", "uploaded-runs", datasetId],
    queryFn: async ({ pageParam, signal }) =>
      readEnvelope(
        await axios.get(endpoints.develop.experimentRuns.list(datasetId), {
          params: { limit: LIST_PAGE, offset: pageParam },
          signal,
        }),
      ),
    initialPageParam: 0,
    getNextPageParam: (last) =>
      last.has_more ? last.offset + last.limit : undefined,
    enabled: Boolean(
      datasetId && endpoints.develop?.experimentRuns?.list?.(datasetId),
    ),
    refetchInterval: ({ state }) =>
      uploadedOf(state.data).some((run) => OPEN_STATUSES.has(run.status))
        ? OPEN_POLL_MS
        : false,
    meta: { errorHandled: true },
  });
  const runs = useMemo(() => uploadedOf(query.data), [query.data]);
  return { ...query, runs };
}

/**
 * One page of a run's rows with their inputs, output and scores: the dataset's
 * results read for that run alone.
 */
export function useUploadedRunResults(datasetId, runId, page) {
  return useQuery({
    queryKey: ["develop", "uploaded-run-results", datasetId, runId, page],
    queryFn: async ({ signal }) =>
      readEnvelope(
        await axios.get(endpoints.develop.datasetRuns.results(datasetId), {
          params: {
            runs: runId,
            baseline: "none",
            page,
            page_size: UPLOADED_RUN_RESULTS_PAGE,
          },
          signal,
        }),
      ),
    enabled: Boolean(
      datasetId &&
        endpoints.develop?.datasetRuns?.results?.(datasetId) &&
        runId,
    ),
    placeholderData: keepPreviousData,
    meta: { errorHandled: true },
  });
}

const FAILED_ITEMS_LIMIT = 500;

/**
 * Why rows of a run failed, by example id. The results read marks such a row
 * `error` but leaves its message out; the run's items carry it.
 */
export function useUploadedRunErrors(runId, enabled) {
  return useQuery({
    queryKey: ["develop", "uploaded-run-errors", runId],
    queryFn: async ({ signal }) =>
      readEnvelope(
        await axios.get(endpoints.develop.experimentRuns.items(runId), {
          params: { status: "failed", limit: FAILED_ITEMS_LIMIT },
          signal,
        }),
      ),
    select: (page) =>
      Object.fromEntries(
        (page.items ?? []).map((item) => [item.example_id, item.error]),
      ),
    enabled: Boolean(
      runId && endpoints.develop?.experimentRuns?.items?.(runId) && enabled,
    ),
    meta: { errorHandled: true },
  });
}
