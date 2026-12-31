import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { pollIntervalFor } from "src/sections/common/Runs/runStatus";
import { analysisKey } from "./analysis";
import { isExperimentPending } from "./experiment-status-refresh";
import { runResultsKey } from "./run-results";
import { datasetRunsKey } from "./runs";

/**
 * Keeps the results of finished runs current while the experiment scores them
 * again (Add and score, Update and re-score, Re-run this eval). The server
 * then marks the experiment Running and leaves each run Completed, so the
 * results reads, which poll on the runs' own status, never start.
 *
 * Follows the experiment detail query of a caller that polls it
 * (experimentStatusRefreshInterval): every read that says the experiment is
 * going reads the results on screen again, and the read that says it ended
 * reads them, the run catalog and the analysis one last time.
 *
 * @param {string} experimentId
 * @param {{data?: object, dataUpdatedAt?: number}} detail  the detail query
 */
export function useScoringResultsRefresh(experimentId, detail) {
  const queryClient = useQueryClient();
  const { data: experiment, dataUpdatedAt } = detail;
  const pendingId = useRef(null);

  useEffect(() => {
    const datasetId = experiment?.dataset_id;
    if (!datasetId || !dataUpdatedAt) return;
    const wasPending = pendingId.current === experimentId;
    const pending = isExperimentPending(experiment.status);
    pendingId.current = pending ? experimentId : null;

    if (pending) {
      // Runs that are going themselves already poll their own results.
      if (pollIntervalFor(experiment.runs)) return;
      queryClient.invalidateQueries(
        {
          queryKey: runResultsKey(datasetId),
          // A refused read is not repeated (and reported) on every poll.
          predicate: (query) => query.state.status !== "error",
        },
        // A read slower than the poll must still land.
        { cancelRefetch: false },
      );
      return;
    }
    if (!wasPending) return;
    [
      runResultsKey(datasetId),
      datasetRunsKey(datasetId),
      analysisKey(datasetId),
      ["experiment", "user-eval-list"],
      ["experiment-list"],
    ].forEach((queryKey) => queryClient.invalidateQueries({ queryKey }));
    // One pass per detail read: dataUpdatedAt changes with each of them.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [queryClient, experimentId, dataUpdatedAt]);
}
