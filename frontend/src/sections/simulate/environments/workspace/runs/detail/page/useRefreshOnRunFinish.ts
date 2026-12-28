import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { runSummaryKey } from "src/api/simulate-environments/runCalls";
import {
  callDetailKeyPrefix,
  compareRunsKeyPrefix,
  runAnalyticsKey,
  runResultsKey,
} from "src/api/simulate-environments/runEvals";
import {
  liveRunKey,
  liveRunTrialsKeyPrefix,
} from "src/api/simulate-environments/liveRun";
import { runCostKey } from "src/api/simulate-environments/runCost";
import { kpisQueryOptions } from "src/hooks/useKpis";
import { ACTIVE_EXECUTION_STATUSES } from "../../runs.constants";

interface RunProgress {
  executionId: string;
  executionStatus: string | null;
  scoringPending: boolean;
  liveSnapshotActive: boolean;
  isLiveRunTerminal: boolean;
}

/** Reads the run's results again when it finishes, or its grading moves on. */
export function useRefreshOnRunFinish({
  executionId,
  executionStatus,
  scoringPending,
  liveSnapshotActive,
  isLiveRunTerminal,
}: RunProgress) {
  // Keep the client bound: `useQueryClient().invalidateQueries` detached from
  // the client throws on `this.#queryCache` in react-query v5.
  const queryClient = useQueryClient();

  const previous = useRef<Pick<
    RunProgress,
    "executionId" | "executionStatus" | "scoringPending"
  > | null>(null);
  useEffect(() => {
    const was = previous.current;
    previous.current = { executionId, executionStatus, scoringPending };
    if (!executionStatus || was?.executionId !== executionId) return;
    const finished =
      ACTIVE_EXECUTION_STATUSES.has(was.executionStatus ?? "") &&
      !ACTIVE_EXECUTION_STATUSES.has(executionStatus);
    const gradingChanged =
      was.executionStatus !== executionStatus &&
      (was.executionStatus === "evaluating" ||
        executionStatus === "evaluating" ||
        ["completed", "failed", "cancelled"].includes(executionStatus));
    if (finished || gradingChanged || (was.scoringPending && !scoringPending)) {
      // The header and every calls page: a filtered page that stopped polling
      // can now match calls whose verdicts just landed.
      queryClient.invalidateQueries({ queryKey: runResultsKey(executionId) });
      queryClient.invalidateQueries({ queryKey: runAnalyticsKey(executionId) });
      queryClient.invalidateQueries({
        queryKey: kpisQueryOptions(executionId).queryKey,
      });
      queryClient.invalidateQueries({ queryKey: compareRunsKeyPrefix });
      queryClient.invalidateQueries({ queryKey: callDetailKeyPrefix });
      queryClient.invalidateQueries({ queryKey: liveRunKey(executionId) });
      queryClient.invalidateQueries({
        queryKey: liveRunTrialsKeyPrefix(executionId),
      });
      queryClient.invalidateQueries({ queryKey: runCostKey(executionId) });
    }
  }, [executionStatus, scoringPending, executionId, queryClient]);

  const previousLiveViewRef = useRef({ executionId, wasLiveActive: false });
  useEffect(() => {
    const previousLive = previousLiveViewRef.current;
    previousLiveViewRef.current = {
      executionId,
      wasLiveActive: liveSnapshotActive,
    };
    if (
      previousLive.executionId === executionId &&
      previousLive.wasLiveActive &&
      isLiveRunTerminal
    ) {
      queryClient.invalidateQueries({ queryKey: runSummaryKey(executionId) });
      queryClient.invalidateQueries({ queryKey: runAnalyticsKey(executionId) });
      queryClient.invalidateQueries({
        queryKey: kpisQueryOptions(executionId).queryKey,
      });
      queryClient.invalidateQueries({ queryKey: compareRunsKeyPrefix });
      queryClient.invalidateQueries({ queryKey: callDetailKeyPrefix });
    }
  }, [executionId, liveSnapshotActive, isLiveRunTerminal, queryClient]);
}
