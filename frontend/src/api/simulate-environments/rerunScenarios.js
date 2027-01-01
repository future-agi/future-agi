import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { agentKeys } from "src/api/agents/agentKeys";
import { apiPath } from "src/api/contracts/api-surface";
import axios, { endpoints } from "src/utils/axios";

import { refreshEnvironmentViews } from "./environmentViews";
import { liveRunKey, liveRunTrialsKeyPrefix } from "./liveRun";
import { resetRunAnalysis } from "./resetRunAnalysis";
import { serverCallFilters, toScenarioRows } from "./runCalls";
import { runCostDetailKey, runCostKey } from "./runCost";
import {
  callDetailKeyPrefix,
  runAnalyticsKey,
  runResultsKey,
} from "./runEvals";

// The largest scenario page the calls endpoint serves.
const PAGE_SIZE = 50;

export const runResumePlanKey = (executionId) => [
  "simulation-run-resume-plan-v3",
  executionId,
];

/**
 * Fetches the retry confirmation plan for an interrupted run: which unfinished
 * trials will restart from their seed, how many finished trials remain
 * untouched, and which live-system tools could act again.
 *
 * @param {string} executionId
 * @param {{ signal?: AbortSignal }} [options]
 * @returns {Promise<import("src/generated/api-contracts/api.schemas").RunResumePlanResponseApi>}
 */
export async function fetchRunResumePlan(executionId, { signal } = {}) {
  const path = apiPath(
    "/simulate/v3/test-executions/{test_execution_id}/resume-plan/",
    { test_execution_id: executionId },
  );
  const { data } = await axios.get(path, { signal });
  return data;
}

/**
 * Loads the resume plan for the Retry interrupted confirmation dialog.
 *
 * @param {string} executionId
 * @param {{ enabled?: boolean }} [options]
 */
export function useRunResumePlan(executionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: runResumePlanKey(executionId),
    queryFn: ({ signal }) => fetchRunResumePlan(executionId, { signal }),
    enabled: Boolean(executionId) && enabled,
    staleTime: 0,
    meta: { errorHandled: true },
  });
}

/**
 * The scenarios behind a set of calls, once each. A re-run works per scenario
 * and repeats it `trials` times, so two trial rows of one scenario are one key.
 */
export const uniqueScenarioKeys = (rows) => [
  ...new Set(rows.map((row) => row?.sourceScenarioKey).filter(Boolean)),
];

/**
 * The calls a re-run inside the run makes again: every trial of each row (a
 * scenario row is all its trials), or the row itself when it has no trials.
 */
export const trialCallIds = (rows) =>
  rows.flatMap((row) => (row.trialIds?.length ? row.trialIds : [row.id]));

/**
 * Every re-runnable row matching `filters`, less the rows in `excludedIds`,
 * as `{ id, sourceScenarioKey, trialIds }`. "Select all matching" never loads those rows,
 * so they are read here, flat (no grouping) and a page at a time, one per
 * scenario as the table lists them. A call with no scenario can't be re-run
 * either way, so it is left out.
 */
export async function listMatchingCalls(
  executionId,
  filters = {},
  excludedIds = [],
) {
  const excluded = new Set(excludedIds);
  const calls = [];
  let page = 1;
  let totalPages = 1;
  do {
    // eslint-disable-next-line no-await-in-loop
    const response = await axios.get(
      endpoints.runResultsV3.calls(executionId),
      {
        params: {
          page,
          page_size: PAGE_SIZE,
          search: "",
          filters: JSON.stringify(serverCallFilters(filters)),
          rows: "scenarios",
        },
      },
    );
    const data = toScenarioRows(response.data);
    (data?.results ?? []).forEach((row) => {
      if (!excluded.has(row.id) && row.source_scenario_key)
        calls.push({
          id: row.id,
          sourceScenarioKey: row.source_scenario_key,
          trialIds: (row.trials ?? []).map((t) => t.call_id).filter(Boolean),
        });
    });
    totalPages = data?.total_pages || 1;
    page += 1;
  } while (page <= totalPages);
  return calls;
}

// What a re-run inside the run sends, and what it says when the run refuses.
function useRerunInRun(executionId, rerunType, refusal) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (callIds) =>
      axios.post(endpoints.testExecutions.rerunExecution(executionId), {
        rerun_type: rerunType,
        call_execution_ids: callIds,
      }),
    onSuccess: (response) => {
      if (rerunType === "call_and_eval")
        resetRunAnalysis(queryClient, executionId);
      // The server answers 200 even when it did not re-run some calls.
      const failed = response?.data?.failed_reruns ?? [];
      if (failed.length)
        enqueueSnackbar(`${failed.length} not re-run: ${failed[0].error}`, {
          variant: "error",
        });
    },
    // The global handler toasts only `{ result }` errors; a run's refusal arrives
    // as `{ error, message }`, and the menu has already closed.
    onError: (error) => {
      if (error?.result) return;
      enqueueSnackbar(error?.message || refusal, { variant: "error" });
    },
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: runResultsKey(executionId) }),
        queryClient.invalidateQueries({
          queryKey: runAnalyticsKey(executionId),
        }),
        queryClient.invalidateQueries({ queryKey: callDetailKeyPrefix }),
        queryClient.invalidateQueries({ queryKey: liveRunKey(executionId) }),
        queryClient.invalidateQueries({
          queryKey: liveRunTrialsKeyPrefix(executionId),
        }),
        queryClient.invalidateQueries({ queryKey: runCostKey(executionId) }),
        refreshEnvironmentViews(queryClient),
        queryClient.invalidateQueries({ queryKey: agentKeys.allRuns }),
      ]),
  });
}

/**
 * Makes chosen calls again inside their own run: each row is refilled with the
 * new result, and the backend keeps the earlier attempt. The run is running
 * again afterwards, so its header and table are refreshed to resume polling.
 */
export const useRerunCallsInRun = (executionId) =>
  useRerunInRun(
    executionId,
    "call_and_eval",
    "Couldn't re-run the selected calls",
  );

/**
 * Grades chosen calls again inside their own run, on the transcripts they
 * already have: no new calls. The harness's own checks stay; only the run's
 * evals are graded again. The run reads as grading afterwards, so its header
 * and table are refreshed to poll until the new scores land.
 */
export const useRerunEvalsInRun = (executionId) =>
  useRerunInRun(
    executionId,
    "eval_only",
    "Couldn't re-run evals on the selected calls",
  );

/**
 * Resumes an interrupted run: only the calls it did not finish run again, inside
 * that same run. Finished calls keep their results and are not charged again.
 * Pass `{ maxCredits }` to raise a run's credit limit and continue.
 * @param {string} executionId
 * @param {{ suppressToast?: boolean }} [options]
 */
export function useResumeRun(executionId, { suppressToast = false } = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    /** @param {{ maxCredits?: number } | undefined} [opts] */
    mutationFn: (opts = undefined) =>
      axios.post(endpoints.testExecutions.rerunExecution(executionId), {
        rerun_type: "call_and_eval",
        unfinished_only: true,
        ...(opts?.maxCredits != null ? { max_credits: opts.maxCredits } : {}),
      }),
    onSuccess: () => resetRunAnalysis(queryClient, executionId),
    // A refusal arrives as `{ error, message }`, which the global handler skips.
    onError: (error) => {
      if (suppressToast || error?.result) return;
      enqueueSnackbar(error?.message || "Couldn't resume this run", {
        variant: "error",
      });
    },
    // Returned, so the mutation stays pending until the run's read has refetched:
    // the button can't be clicked again while the run still reads as interrupted.
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: runResultsKey(executionId) }),
        queryClient.invalidateQueries({
          queryKey: runAnalyticsKey(executionId),
        }),
        queryClient.invalidateQueries({
          queryKey: runResumePlanKey(executionId),
        }),
        queryClient.invalidateQueries({
          queryKey: runCostDetailKey(executionId),
        }),
        queryClient.invalidateQueries({ queryKey: callDetailKeyPrefix }),
        queryClient.invalidateQueries({ queryKey: liveRunKey(executionId) }),
        queryClient.invalidateQueries({
          queryKey: liveRunTrialsKeyPrefix(executionId),
        }),
        queryClient.invalidateQueries({ queryKey: runCostKey(executionId) }),
        refreshEnvironmentViews(queryClient),
        queryClient.invalidateQueries({ queryKey: agentKeys.allRuns }),
      ]),
  });
}
