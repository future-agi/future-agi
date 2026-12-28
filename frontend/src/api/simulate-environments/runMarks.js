import { useMutation, useQueryClient } from "@tanstack/react-query";

import axios from "src/utils/axios";
import { uncontractedApiPath } from "src/api/contracts/api-surface";
import { compareRunsKeyPrefix, runResultsKey } from "./runEvals";

/** What a finished run can be marked as, for the comparisons it's in. */
export const RUN_MARK = Object.freeze({
  // The same agent, run again on newer environment or scenario versions.
  BRIDGE: "bridge",
  // Later runs are read against this one.
  BASELINE: "baseline",
});

/**
 * A run's mark: "bridge", "baseline" or null. Undefined from a server that
 * doesn't keep marks, where nothing about them is offered.
 * @param {?Object} raw  A run as any run endpoint sends it.
 * @returns {string | null | undefined}
 */
export const runMarkOf = (raw) =>
  raw?.comparison_mark === undefined
    ? undefined
    : raw.comparison_mark?.kind ?? null;

const markPath = (executionId) =>
  uncontractedApiPath(
    "/simulate/v3/test-executions/{test_execution_id}/comparison-mark/",
    { test_execution_id: executionId },
  );

/** Marks a run, or clears its mark with null. */
export function useMarkRun(executionId) {
  const queryClient = useQueryClient();
  return useMutation({
    /** @param {string | null} kind */
    mutationFn: (kind) =>
      axios.put(markPath(executionId), { kind }).then((res) => res.data),
    // Returned, so the button stays busy until the page shows the new mark.
    onSuccess: () =>
      Promise.all(
        [
          runResultsKey(executionId),
          ["run-test-executions"],
          compareRunsKeyPrefix,
        ].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
      ),
  });
}
