import { useCallback, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";

// The saved-evals lists for datasets (queryKey from getUserEvalListKey).
const EVAL_LIST_PREFIX = ["develop", "user-eval-list"];

const isEvalListQuery = (queryKey) =>
  queryKey?.[0] === EVAL_LIST_PREFIX[0] && queryKey?.[1] === EVAL_LIST_PREFIX[1];

// Whether the saved eval behind `sourceId` is a code eval, read from the
// cached saved-evals lists. The cache stores the raw axios response, so both
// that shape and a select-transformed one are accepted.
export const isCodeEvalSource = (queryClient, sourceId) => {
  if (!sourceId || typeof queryClient?.getQueriesData !== "function") {
    return false;
  }
  const queries = queryClient.getQueriesData({ queryKey: EVAL_LIST_PREFIX });
  for (const [, raw] of queries) {
    const evals =
      raw?.data?.result?.evals || raw?.result?.evals || raw?.evals || [];
    const match = evals.find(
      (e) =>
        e.id === sourceId ||
        e.user_eval_id === sourceId ||
        e.userEvalId === sourceId,
    );
    if (match) {
      return (match.eval_type || match.evalType) === "code";
    }
  }
  return false;
};

// Re-renders the caller only when the answer changes: on any update to a
// saved-evals list, including the first one arriving after the cell has
// rendered. Other query cache events are ignored.
export const useIsCodeEvalColumn = (sourceId) => {
  const queryClient = useQueryClient();
  const subscribe = useCallback(
    (onChange) => {
      if (typeof queryClient?.getQueryCache !== "function") return () => {};
      return queryClient.getQueryCache().subscribe((event) => {
        if (isEvalListQuery(event?.query?.queryKey)) onChange();
      });
    },
    [queryClient],
  );
  const getSnapshot = useCallback(
    () => isCodeEvalSource(queryClient, sourceId),
    [queryClient, sourceId],
  );
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
};
