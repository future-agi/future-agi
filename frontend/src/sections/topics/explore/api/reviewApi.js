import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { invalidateTopics, topicsKeys } from "./topicsKeys";
import { useTopicsRefetchInterval } from "../useTopicsRefetchInterval";
import { REVIEW_DECISION_KEY } from "../live/reviewDecisions";

// Review new topics: the open suggestions (E23), a decision on one (E24) and
// a suggestion's mini-map (E35). Errors are the axios customError
// {statusCode, code, message}.

const result = (response) => response?.data?.result;

// The decisions that take the item off the list straight away.
const REMOVES = new Set(["accept", "merge", "ignore"]);

/** The open suggestions of one lens, or of every lens when `lens` is null. */
export function useTopicReview(projectId, lens = null) {
  const refetchInterval = useTopicsRefetchInterval(projectId);
  return useQuery({
    queryKey: topicsKeys.review(projectId, lens ?? null),
    enabled: Boolean(projectId),
    queryFn: async ({ signal }) =>
      result(
        await axios.get(apiPath("/tracer/topics/review/"), {
          params: { project_id: projectId, ...(lens ? { lens } : {}) },
          signal,
        }),
      ) ?? { items: [] },
    refetchInterval,
    meta: { errorHandled: true },
  });
}

/**
 * Add (accept), merge, ignore or reopen one suggestion. Accept, merge and
 * ignore take the item off the cached list at once and put it back if the
 * server refuses. Resolves to {topic_id, taxonomy_version, resort}.
 */
export function useReviewDecision() {
  const queryClient = useQueryClient();
  return useMutation({
    // The map draws a decision made anywhere (the Review drawer too) at once.
    mutationKey: REVIEW_DECISION_KEY,
    mutationFn: async ({ itemId, action, into = null, name = null }) =>
      result(
        await axios.post(
          apiPath("/tracer/topics/review/{item_id}/", { item_id: itemId }),
          { action, into, name },
        ),
      ),
    onMutate: async ({ projectId, itemId, action, listLens = null }) => {
      if (!REMOVES.has(action)) return {};
      const key = topicsKeys.review(projectId, listLens ?? null);
      // Exact: the mini-maps live under this key too and keep loading.
      await queryClient.cancelQueries({ queryKey: key, exact: true });
      const previous = queryClient.getQueryData(key);
      if (previous?.items) {
        queryClient.setQueryData(key, {
          ...previous,
          items: previous.items.filter((item) => item.id !== itemId),
        });
      }
      return { key, previous };
    },
    onError: (_error, _variables, context) => {
      if (context?.key && context.previous !== undefined) {
        queryClient.setQueryData(context.key, context.previous);
      }
    },
    // The decision is answered as soon as the server has it: the reads it
    // changes (the map among them) refresh behind, without holding up the
    // message that says what happened.
    onSettled: (_data, _error, { projectId }) => {
      invalidateTopics(queryClient, projectId);
    },
    meta: { errorHandled: true },
  });
}

const NOT_RETRIED = new Set([404, 409]);

/**
 * A suggestion's mini-map: island, merge target and context points. Pass a
 * null `reviewId` to read nothing.
 */
export function useReviewMiniMap(projectId, reviewId) {
  return useQuery({
    queryKey: [...topicsKeys.review(projectId, null), "mini", reviewId],
    enabled: Boolean(projectId) && Boolean(reviewId),
    queryFn: async ({ signal }) =>
      result(
        await axios.get(apiPath("/tracer/topics/map/mini/"), {
          params: { project_id: projectId, review_id: reviewId },
          signal,
        }),
      ),
    staleTime: 5 * 60_000,
    retry: (failures, error) =>
      !NOT_RETRIED.has(error?.statusCode) && failures < 2,
    meta: { errorHandled: true },
  });
}
