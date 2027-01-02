import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";

/**
 * Reviewer verdicts on a finished run's graders, the agreement between each
 * grader and those verdicts, and grading the labelled calls again.
 */

const overridesPath = (executionId) =>
  apiPath("/simulate/test-executions/{test_execution_id}/verdict-overrides/", {
    test_execution_id: executionId,
  });

const agreementPath = (executionId) =>
  apiPath("/simulate/test-executions/{test_execution_id}/grader-agreement/", {
    test_execution_id: executionId,
  });

const regradePath = (executionId) =>
  apiPath(
    "/simulate/test-executions/{test_execution_id}/grader-agreement/regrade/",
    { test_execution_id: executionId },
  );

export const verdictOverridesKey = (executionId) => [
  "run-verdict-overrides",
  executionId,
];
export const graderAgreementKey = (executionId) => [
  "run-grader-agreement",
  executionId,
];

// The run states whose verdicts can be reviewed.
export const REVIEWABLE_RUN_STATUSES = new Set(["completed", "failed"]);

export const VERDICT_OPTIONS = [
  { value: "pass", label: "Pass" },
  { value: "fail", label: "Fail" },
  { value: "na", label: "N/A" },
];

export const getVerdictOverrides = async (executionId, { signal } = {}) =>
  (await axios.get(overridesPath(executionId), { signal })).data?.overrides ??
  [];

export const getGraderAgreement = async (executionId, { signal } = {}) =>
  (await axios.get(agreementPath(executionId), { signal })).data?.graders ?? [];

export function useVerdictOverrides(executionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: verdictOverridesKey(executionId),
    queryFn: ({ signal }) => getVerdictOverrides(executionId, { signal }),
    enabled: Boolean(executionId) && enabled,
    meta: { errorHandled: true },
  });
}

export function useGraderAgreement(executionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: graderAgreementKey(executionId),
    queryFn: ({ signal }) => getGraderAgreement(executionId, { signal }),
    enabled: Boolean(executionId) && enabled,
    meta: { errorHandled: true },
  });
}

function useRefreshCalibration(executionId) {
  const queryClient = useQueryClient();
  return () => {
    queryClient.invalidateQueries({
      queryKey: verdictOverridesKey(executionId),
    });
    queryClient.invalidateQueries({
      queryKey: graderAgreementKey(executionId),
    });
  };
}

// mutate({ callId, graderKey, verdict, note })
export function useSetVerdictOverride(executionId) {
  const refresh = useRefreshCalibration(executionId);
  return useMutation({
    mutationFn: async ({ callId, graderKey, verdict, note = "" }) =>
      (
        await axios.put(overridesPath(executionId), {
          call_execution_id: callId,
          grader_key: graderKey,
          verdict,
          note,
        })
      ).data,
    onSuccess: refresh,
    meta: { errorHandled: true },
  });
}

// mutate({ callId, graderKey })
export function useClearVerdictOverride(executionId) {
  const refresh = useRefreshCalibration(executionId);
  return useMutation({
    mutationFn: async ({ callId, graderKey }) =>
      (
        await axios.delete(overridesPath(executionId), {
          data: { call_execution_id: callId, grader_key: graderKey },
        })
      ).data,
    onSuccess: refresh,
    meta: { errorHandled: true },
  });
}

// mutate({ graderKey }) -> { regraded_calls, failed_calls, before, after }
export function useRegradeLabelledCalls(executionId) {
  const queryClient = useQueryClient();
  const refresh = useRefreshCalibration(executionId);
  return useMutation({
    mutationFn: async ({ graderKey }) =>
      (await axios.post(regradePath(executionId), { grader_key: graderKey }))
        .data,
    onSuccess: () => {
      refresh();
      // The labelled calls hold the revised grader's verdicts now.
      queryClient.invalidateQueries({
        queryKey: ["simulation-run-results-v3", executionId],
      });
    },
    meta: { errorHandled: true },
  });
}

/** Agreement as a whole percentage, or an em dash when there is none. */
export const percent = (value) =>
  value == null ? "—" : `${Math.round(value * 100)}%`;

/** Kappa to two decimals, or an em dash when it is undefined. */
export const kappaText = (value) => (value == null ? "—" : value.toFixed(2));
