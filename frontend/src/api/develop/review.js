// Human review of experiment results (PRODUCT-SPEC §3.11 Review tab, §3.12,
// C9). A review session is an annotation queue whose `metadata.kind` is
// "experiment_review" (one queue per run pair, or per run for a rubric);
// starting one reuses the existing queue create + add-items calls. In-drawer
// votes go through V2 `POST datasets/{id}/result-reviews/`, which finds or
// creates that queue and item and submits.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import axios, { endpoints } from "src/utils/axios";
import { fetchReadPages, readEnvelope } from "src/api/develop/runs";
import {
  annotationQueueEndpoints,
  annotationQueueKeys,
} from "src/api/annotation-queues/annotation-queues";
import { isQueueAnnotatorRole } from "src/sections/annotations/queues/constants";
import {
  REVIEW_KIND,
  matchingReviewQueues,
  reviewQueueFor,
} from "src/sections/develop-detail/Review/reviewModel";

export const reviewKeys = {
  all: ["develop", "experiment-review"],
  queues: (datasetId) => ["develop", "experiment-review", "queues", datasetId],
  ids: (datasetId, params) => [
    "develop",
    "experiment-review",
    "ids",
    datasetId,
    params,
  ],
};

/**
 * The viewer's experiment-review queues on a dataset (every annotation queue
 * whose metadata is `{kind: "experiment_review", dataset_id}`), newest first.
 * Reads the existing queue list. The server sends that metadata as `review`;
 * the prototype server as `metadata`, the name every reader here uses.
 */
export function useExperimentReviewQueues(datasetId, options = {}) {
  const { enabled = true, ...queryOptions } = options;
  const { user } = useSafeAuthContext();
  // The list has every queue of the workspace, but a review's rows are given to
  // its own annotators only: for anyone else, an admin too, it opens empty.
  const annotates = (queue) =>
    (queue.annotators ?? []).some(
      (member) =>
        String(member.user_id) === String(user?.id) &&
        isQueueAnnotatorRole(member),
    );
  return useQuery({
    queryKey: reviewKeys.queues(datasetId),
    queryFn: () =>
      axios.get(annotationQueueEndpoints.list, {
        params: { limit: 200, include_counts: true },
      }),
    select: (res) =>
      (res?.data?.results ?? [])
        .map((q) => (q?.review ? { ...q, metadata: q.review } : q))
        .filter(
          (q) =>
            q?.metadata?.kind === REVIEW_KIND &&
            (!datasetId || q.metadata.dataset_id === datasetId) &&
            (!q.review || annotates(q)),
        ),
    enabled: Boolean(datasetId) && enabled,
    staleTime: 10_000,
    ...queryOptions,
  });
}

/** The review queue for a pair (pairwise, either order) or a run (rubric). */
export function useReviewQueueFor(datasetId, { mode, runA, runB, runId }) {
  const query = useExperimentReviewQueues(datasetId);
  const queue = reviewQueueFor(query.data ?? [], { mode, runA, runB, runId });
  return { ...query, queue };
}

export { matchingReviewQueues };

/**
 * R3 with `ids_only=true`: the example ids of a results view, in a sort.
 * params: { runs:[id], baseline, filters:[pill], sort, search }.
 * Resolves the complete bounded `{ total, example_ids }` selection, or rejects.
 */
export async function fetchResultExampleIds(datasetId, params) {
  const { runs, baseline, filters, sort, search } = params;
  const res = await fetchReadPages(
    endpoints.develop.datasetRuns.results(datasetId),
    {
      runs: (runs ?? []).join(","),
      baseline,
      filters: filters?.length ? JSON.stringify(filters) : undefined,
      sort: sort || undefined,
      search: search || undefined,
      ids_only: true,
      page_size: 1000,
    },
    { collection: "example_ids" },
  );
  const result = readEnvelope(res);
  return {
    total: result.total,
    example_ids: result.example_ids,
  };
}

/** Counted row sources for StartReviewDialog (R3 ids_only, cached). */
export function useResultExampleIds(datasetId, params, options = {}) {
  const { enabled = true, ...queryOptions } = options;
  return useQuery({
    queryKey: reviewKeys.ids(datasetId, params),
    queryFn: () => fetchResultExampleIds(datasetId, params),
    enabled: Boolean(datasetId) && (params?.runs?.length ?? 0) > 0 && enabled,
    staleTime: 15_000,
    ...queryOptions,
  });
}

/**
 * R3 page 0 with one row: `summary.metrics` (and the total) of a view, used
 * to pick the primary metric for "Regressions first".
 */
export function useResultSummary(datasetId, { runs, baseline }, options = {}) {
  const { enabled = true, ...queryOptions } = options;
  return useQuery({
    queryKey: [...reviewKeys.all, "summary", datasetId, runs, baseline],
    queryFn: () =>
      axios.get(endpoints.develop.datasetRuns.results(datasetId), {
        params: {
          runs: (runs ?? []).join(","),
          baseline,
          page: 0,
          page_size: 1,
        },
      }),
    select: (res) => res?.data?.result?.summary ?? null,
    enabled: Boolean(datasetId) && (runs?.length ?? 0) > 0 && enabled,
    staleTime: 30_000,
    ...queryOptions,
  });
}

// Results grids, analysis and run reads that show human preference.
const refreshesAfterVote = (queryKey) => {
  const key = JSON.stringify(queryKey ?? []);
  return (
    key.includes("results") ||
    key.includes("analysis") ||
    key.includes("dataset-runs") ||
    key.includes("experiment-review")
  );
};

/**
 * V2 · POST datasets/{id}/result-reviews/. mutate(body) where body =
 * `{example_id, mode:"pairwise", run_a, run_b, values:[{label_id, value}],
 * notes, blind, left}` or `{example_id, mode:"rubric", run_id, values,
 * notes}`. `values: [{label_id, value: null}]` clears the viewer's vote.
 */
export function useSubmitResultReview(datasetId, options = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body) =>
      axios.post(endpoints.develop.datasetRuns.resultReviews(datasetId), body),
    ...options,
    onSuccess: (res, vars, ctx) => {
      queryClient.invalidateQueries({
        predicate: (q) => refreshesAfterVote(q.queryKey),
      });
      queryClient.invalidateQueries({ queryKey: annotationQueueKeys.all });
      options.onSuccess?.(res?.data?.result ?? null, vars, ctx);
    },
    onError: (error, vars, ctx) => {
      const msg =
        error?.response?.data?.result ||
        error?.result ||
        "Could not save the review";
      enqueueSnackbar(typeof msg === "string" ? msg : "Could not save", {
        variant: "error",
      });
      options.onError?.(error, vars, ctx);
    },
  });
}

/** The viewer's next item in a queue (`items/next-item/`), or null. */
export async function fetchNextReviewItemId(queueId) {
  try {
    const res = await axios.get(annotationQueueEndpoints.nextItem(queueId));
    const data = res?.data?.result ?? res?.data;
    return data?.item?.id ?? null;
  } catch {
    return null;
  }
}

// ------------------------------------------------ W4 C1 · review corrections
// A reviewer's corrected expected answer is a suggested change to the
// dataset (MOCK/CONTRACT.md "W4" ReviewCorrection); the owner accepts or
// dismisses each one and saves the accepted ones as a version (N2).
export const correctionKeys = {
  all: ["develop", "review-corrections"],
  list: (datasetId, params) => [
    "develop",
    "review-corrections",
    datasetId,
    params ?? {},
  ],
};

/** Fetch bounded pages of `{corrections, total, can_apply}` (optionally one queue). */
export function useReviewCorrections(datasetId, params = {}, options = {}) {
  const { enabled = true, ...queryOptions } = options;
  return useQuery({
    queryKey: correctionKeys.list(datasetId, params),
    queryFn: async () => {
      const corrections = [];
      // Keep every request bounded and refuse an unexpectedly large review,
      // rather than presenting a truncated list as all of its corrections.
      for (let page = 0; page < 100; page += 1) {
        // eslint-disable-next-line no-await-in-loop
        const response = await axios.get(
          endpoints.develop.w4.corrections(datasetId),
          {
            params: {
              status: params.status || undefined,
              queue_id: params.queueId || undefined,
              page,
              page_size: 100,
            },
          },
        );
        const result = response.data.result;
        corrections.push(...result.corrections);
        if (!result.has_more)
          return { data: { result: { ...result, corrections } } };
      }
      throw new Error("Too many corrections. Select one review to continue.");
    },
    select: (res) => res?.data?.result ?? null,
    enabled: Boolean(datasetId) && enabled,
    staleTime: 5_000,
    // The block shows its own error with Retry.
    meta: { errorHandled: true },
    ...queryOptions,
  });
}

/** POST a suggestion: `{row_id, column_id, value, reason, source?}`. */
export async function postCorrection(datasetId, body) {
  const res = await axios.post(
    endpoints.develop.w4.corrections(datasetId),
    body,
  );
  return res?.data?.result ?? null;
}

/** Owner decision: `{status: "applied" | "dismissed"}`; server creates the version. */
export async function patchCorrection(datasetId, correctionId, patch) {
  const res = await axios.patch(
    endpoints.develop.w4.correction(datasetId, correctionId),
    patch,
  );
  return res?.data?.result ?? null;
}

/** Decisions update cells, versions and history as well as the proposal. */
export const refreshCorrections = (queryClient) =>
  queryClient.invalidateQueries({
    predicate: ({ queryKey }) => {
      const key = JSON.stringify(queryKey);
      return (
        key.includes("develop") ||
        key.includes("dataset") ||
        key.includes("row-activity")
      );
    },
  });
