import { useMutation, useQueryClient } from "@tanstack/react-query";
import { harnessEnvironmentKey } from "./environment";
import { runEvaluationsAgain } from "./harnessEnvironments";
import { liveRunKey, liveRunTrialsKeyPrefix } from "./liveRun";
import { runCostKey } from "./runCost";

// Prefixes of the run page's own reads: the header summary and every table
// page share the first, analytics has its own.
export const runResultsKeyPrefix = ["simulation-run-results-v3"];
export const runAnalyticsKeyPrefix = ["simulation-run-analytics-v3"];
export const runTestExecutionsKeyPrefix = ["run-test-executions"];
export const liveRunKeyPrefix = ["simulation-live-run"];
export const liveRunTrialKeyPrefix = ["simulation-live-trial"];

export const runResultsKey = (executionId) => [
  ...runResultsKeyPrefix,
  executionId,
];
export const runAnalyticsKey = (executionId) => [
  ...runAnalyticsKeyPrefix,
  executionId,
];
// Every run comparison: a change to either run's evals changes it, so the
// whole prefix is refreshed (after a re-grade, once grading finishes).
export const compareRunsKeyPrefix = ["harness-run-compare"];
// Every call drawer's detail. Each is keyed by its call alone, and a
// re-grade touches every call of the run, so the whole prefix is refreshed.
export const callDetailKeyPrefix = ["simulation-call-detail-v3"];

// Refreshing the run's reads is what makes the header and table pick up
// `evaluating` straight away; both then poll until grading finishes.
export function refreshGradedRun(queryClient, executionId) {
  queryClient.invalidateQueries({ queryKey: runResultsKey(executionId) });
  queryClient.invalidateQueries({ queryKey: runAnalyticsKey(executionId) });
  queryClient.invalidateQueries({ queryKey: liveRunKey(executionId) });
  queryClient.invalidateQueries({
    queryKey: liveRunTrialsKeyPrefix(executionId),
  });
  queryClient.invalidateQueries({ queryKey: runCostKey(executionId) });
  // A call drawer opened from here on must not serve the old verdict.
  queryClient.invalidateQueries({ queryKey: callDetailKeyPrefix });
}

// Changing an environment's required evals, pass thresholds, or applied set
// re-evaluates pass/fail verdicts and summary pass rates across its runs.
// Invalidate every run-level read so switching tabs never serves stale figures.
export function refreshEnvironmentRunVerdicts(
  queryClient,
  { envId, runTestId } = {},
) {
  queryClient.invalidateQueries({
    queryKey: runTestId
      ? [...runTestExecutionsKeyPrefix, runTestId]
      : runTestExecutionsKeyPrefix,
  });
  queryClient.invalidateQueries({ queryKey: runResultsKeyPrefix });
  queryClient.invalidateQueries({ queryKey: runAnalyticsKeyPrefix });
  queryClient.invalidateQueries({ queryKey: callDetailKeyPrefix });
  queryClient.invalidateQueries({
    queryKey: envId ? [...compareRunsKeyPrefix, envId] : compareRunsKeyPrefix,
  });
  queryClient.invalidateQueries({ queryKey: liveRunKeyPrefix });
  queryClient.invalidateQueries({ queryKey: liveRunTrialKeyPrefix });
}

/**
 * Grade chosen evals again on one finished run of an environment, without
 * rerunning its calls. `id` is the environment id.
 */
export function useRunNewEvals() {
  const queryClient = useQueryClient();
  return useMutation({
    // The drawer shows refusals itself.
    meta: { errorHandled: true },
    mutationFn: ({ id, executionId, evalConfigIds, enableToolEvaluation }) =>
      enableToolEvaluation !== undefined
        ? runEvaluationsAgain(id, executionId, evalConfigIds, {
            enableToolEvaluation,
          })
        : runEvaluationsAgain(id, executionId, evalConfigIds),
    onSuccess: (_data, { id, executionId, enableToolEvaluation }) => {
      refreshGradedRun(queryClient, executionId);
      // Enabling tool-call checks resolves the debug-analysis scoring warning
      // and updates the environment's tool-call toggle.
      queryClient.invalidateQueries({
        queryKey: ["debug-analysis", executionId],
      });
      if (enableToolEvaluation !== undefined && id) {
        queryClient.invalidateQueries({ queryKey: harnessEnvironmentKey(id) });
      }
    },
    // After a timeout or a server error grading may have started anyway, and
    // the header does not poll a run it reads as completed. A 409 means the
    // run has moved on from what the page shows. Any other 4xx is a refusal
    // that leaves the run as it was.
    onError: (error, { executionId }) => {
      const status = error?.statusCode;
      if (status == null || status >= 500 || status === 409) {
        queryClient.invalidateQueries({ queryKey: runResultsKey(executionId) });
        queryClient.invalidateQueries({ queryKey: liveRunKey(executionId) });
        queryClient.invalidateQueries({
          queryKey: liveRunTrialsKeyPrefix(executionId),
        });
        queryClient.invalidateQueries({ queryKey: runCostKey(executionId) });
      }
    },
  });
}
