import { useMemo } from "react";

import { useRunCalls } from "src/api/simulate-environments/runCalls";
import { MAX_ASK_CALLS } from "src/api/simulate-environments/runAsks";

/*
  The run's calls, keyed by id: each one's scenario, actor, trial and the
  run's own task-check outcome. The Evaluate tab reads them for the scope
  counts, the "Every trial" grid (grouped by scenario, red base where the
  task checks failed) and the table against the task checks.

  The page holds no full list of the run's calls (its header reads one row,
  the calls table one page of 50), so this is one more read of the same calls
  endpoint through the same hook and cache: ungrouped, as many as one ask can
  take (the endpoint's own page cap is the same 500).
*/
export default function useRunCallIndex(executionId, { enabled = true } = {}) {
  const { tasks, count, isFirstLoad, error } = useRunCalls(executionId, {
    limit: MAX_ASK_CALLS,
    groupBy: "",
    enabled,
  });
  return useMemo(() => {
    const byId = new Map(tasks.map((call) => [call.id, call]));
    const ofStatus = (status) =>
      tasks.filter((call) => call.status === status).map((call) => call.id);
    return {
      byId,
      count,
      // Every call is held only when the run has no more than one ask takes.
      complete: tasks.length >= count,
      failedIds: ofStatus("failed"),
      passedIds: ofStatus("passed"),
      isLoading: isFirstLoad,
      error,
    };
  }, [tasks, count, isFirstLoad, error]);
}
