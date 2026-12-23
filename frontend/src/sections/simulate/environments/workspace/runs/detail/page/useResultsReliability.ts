import { useRunReliability } from "src/api/simulate-environments/runAnalytics";

interface ResultsReliabilityInput {
  showLiveResultsHeader: boolean;
  runLoaded: boolean;
  live: boolean;
  runPending: boolean;
}

/**
 * The scenario pass rate the live results header shows. It is read once the run
 * has finished; until then the header waits for it instead of a trial rate.
 */
export function useResultsReliability(
  executionId: string,
  {
    showLiveResultsHeader,
    runLoaded,
    live,
    runPending,
  }: ResultsReliabilityInput,
) {
  const reliabilityEnabled = showLiveResultsHeader && runLoaded && !live;
  const runReliabilityQuery = useRunReliability(executionId, {
    enabled: reliabilityEnabled,
  });
  const runReliability = runReliabilityQuery?.data ?? null;
  const waitingForReliabilityTrigger =
    showLiveResultsHeader && !reliabilityEnabled && (live || runPending);
  const runReliabilityPending = Boolean(
    showLiveResultsHeader &&
      !runReliability &&
      (runReliabilityQuery?.isLoading ||
        ((reliabilityEnabled || waitingForReliabilityTrigger) &&
          runReliabilityQuery?.isPending)),
  );
  return { runReliability, runReliabilityPending };
}
