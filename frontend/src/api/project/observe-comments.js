// Observe comment threads on a trace, span or session (tracer.ObserveComment).
// Paths: endpoints.project.observeComments. Every response is
// `{status, result}`; the hooks hand back `result`.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

export const OBSERVE_COMMENT_TARGETS = Object.freeze(["span", "trace", "session"]);
export const OBSERVE_COMMENT_MAX_LENGTH = 10000;

const resultOf = (res) => res?.data?.result ?? null;

export const observeCommentKeys = {
  all: ["observe-comments"],
  thread: (projectId, targetType, targetId) => [
    "observe-comments",
    "thread",
    projectId,
    targetType,
    targetId,
  ],
  counts: (projectId, targetType, targetIds) => [
    "observe-comments",
    "counts",
    projectId,
    targetType,
    [...(targetIds ?? [])].sort().join(","),
  ],
};

/** The server's error text for a toast (axios rejects with the body). */
export const observeCommentError = (error, fallback) =>
  (typeof error?.result === "string" ? error.result : null) ??
  error?.detail ??
  error?.error ??
  error?.message ??
  fallback;

/** GET /tracer/observe-comments/ → `{comments, count}`, oldest first. */
export function useObserveComments(
  projectId,
  targetType,
  targetId,
  { enabled = true, ...options } = {},
) {
  return useQuery({
    queryKey: observeCommentKeys.thread(projectId, targetType, targetId),
    queryFn: () =>
      axios.get(endpoints.project.observeComments.list(), {
        params: {
          project_id: projectId,
          target_type: targetType,
          target_id: targetId,
        },
      }),
    select: (res) => {
      const result = resultOf(res) ?? {};
      return {
        comments: Array.isArray(result.comments) ? result.comments : [],
        count: Number(result.count ?? result.comments?.length ?? 0),
      };
    },
    enabled: Boolean(enabled && projectId && targetType && targetId),
    ...options,
  });
}

/** GET /tracer/observe-comments/counts/ → `{[targetId]: n}`. */
export function useObserveCommentCounts(
  projectId,
  targetType,
  targetIds,
  { enabled = true, ...options } = {},
) {
  const ids = (targetIds ?? []).filter(Boolean);
  return useQuery({
    queryKey: observeCommentKeys.counts(projectId, targetType, ids),
    queryFn: () =>
      axios.get(endpoints.project.observeComments.counts(), {
        params: {
          project_id: projectId,
          target_type: targetType,
          target_ids: ids.join(","),
        },
      }),
    select: (res) => resultOf(res)?.counts ?? {},
    enabled: Boolean(enabled && projectId && targetType && ids.length),
    staleTime: 30_000,
    ...options,
  });
}

const invalidateTarget = (queryClient, projectId, targetType, targetId) => {
  queryClient.invalidateQueries({
    queryKey: observeCommentKeys.thread(projectId, targetType, targetId),
  });
  queryClient.invalidateQueries({
    queryKey: ["observe-comments", "counts", projectId, targetType],
  });
};

/**
 * POST /tracer/observe-comments/ with
 * `{body, mentioned_user_ids}` → the new Comment.
 */
export function usePostObserveComment(projectId, targetType, targetId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ body, mentionedUserIds = [] }) =>
      axios.post(endpoints.project.observeComments.list(), {
        project_id: projectId,
        target_type: targetType,
        target_id: targetId,
        body,
        mentioned_user_ids: mentionedUserIds,
      }),
    onSuccess: () =>
      invalidateTarget(queryClient, projectId, targetType, targetId),
  });
}

/** DELETE /tracer/observe-comments/{id}/ (author only, soft delete). */
export function useDeleteObserveComment(projectId, targetType, targetId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (commentId) =>
      axios.delete(endpoints.project.observeComments.detail(commentId)),
    onSuccess: () =>
      invalidateTarget(queryClient, projectId, targetType, targetId),
  });
}
