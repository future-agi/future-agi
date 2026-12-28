import { useLiveRun } from "src/api/simulate-environments/liveRun";
import { isTerminalLiveRunStatus } from "src/api/simulate-environments/liveRun.constants";

const EMPTY_LIVE_TRIALS = Object.freeze([]);

/**
 * The live run of this page's execution. An answer that names another execution
 * is stale: it is hidden, and reads as still loading.
 */
export function useMatchedLiveRun(
  executionId: string,
  { liveViewAllowed }: { liveViewAllowed: boolean },
) {
  const liveRun = useLiveRun(executionId, {
    enabled: liveViewAllowed && Boolean(executionId),
  });
  const liveRunMatchesCurrent =
    Boolean(liveRun?.run) &&
    (!liveRun.run.test_execution_id ||
      liveRun.run.test_execution_id === executionId);
  const matchedLiveRun = liveRunMatchesCurrent ? liveRun.run : null;
  const matchedLiveTrials = liveRunMatchesCurrent
    ? liveRun.trials
    : EMPTY_LIVE_TRIALS;
  const matchedLiveSnapshot = liveRunMatchesCurrent ? liveRun.snapshot : null;
  const isStaleLiveRun = Boolean(liveRun?.run) && !liveRunMatchesCurrent;
  const matchedLiveRunState = liveRunMatchesCurrent
    ? liveRun
    : {
        ...liveRun,
        snapshot: null,
        run: null,
        trials: EMPTY_LIVE_TRIALS,
        serverNow: null,
        isTerminal: false,
        isLoading: Boolean(liveRun?.isLoading || isStaleLiveRun),
      };
  const isLiveRunTerminal = Boolean(
    liveRunMatchesCurrent &&
      (liveRun.isTerminal || isTerminalLiveRunStatus(matchedLiveRun?.status)),
  );
  const liveSnapshotActive = Boolean(
    liveViewAllowed && matchedLiveRun?.status && !isLiveRunTerminal,
  );
  const liveSnapshotPending = Boolean(
    liveViewAllowed &&
      Boolean(executionId) &&
      (liveRun.isLoading || isStaleLiveRun) &&
      !matchedLiveSnapshot &&
      !liveRun.error,
  );
  return {
    matchedLiveRun,
    matchedLiveTrials,
    matchedLiveRunState,
    isStaleLiveRun,
    isLiveRunTerminal,
    liveSnapshotActive,
    liveSnapshotPending,
  };
}
