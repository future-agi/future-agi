import { useMemo } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { DEBUG_FAILURES_REFUSALS } from "src/api/simulate-environments/debugFailuresRule";
import { runResultsKey } from "./runEvals";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

/**
 * The Debug-failures data source.
 *
 * `POST …/debug-analysis/` queues one Omega job per call of a completed run.
 * The run's evals decide which goals broke on which calls; Omega explains how,
 * and grouping clusters its explanations into the ways each goal broke. Goal
 * counts arrive computed, so a card's number always matches its View link;
 * one-off rows are grouped and counted client-side.
 */

export const DEBUG_ANALYSIS_WORKING_STATES = ["pending", "running"];

// Stop waiting for clusters after this long: a report whose grouping never
// settles (e.g. grouping disabled) must not be polled or promised forever.
const GROUPING_WAIT_MS = 10 * 60 * 1000;

const groupingIsLive = (report, now = Date.now()) =>
  report?.grouping_status === "pending" &&
  now - Date.parse(report?.recorded_at ?? 0) < GROUPING_WAIT_MS;

// The eval's own pass condition, e.g. `the agent says exactly "Hi there…"`.
const passWhen = (criteria) =>
  String(criteria ?? "")
    .match(/^Pass when:\s*(.+)$/m)?.[1]
    ?.trim() || null;

const mapWay = (way) => ({
  id: way.id,
  title: way.title,
  phrase: way.phrase,
  callIds: way.call_ids ?? [],
});

export function mapDebugAnalysis(raw) {
  const status = raw?.status ?? "not_requested";
  const report = raw?.report ?? null;
  const summary = raw?.summary ?? null;
  const cost = raw?.cost ?? null;
  const scoringWarning = raw?.scoring_warning ?? null;
  return {
    status,
    isWorking: DEBUG_ANALYSIS_WORKING_STATES.includes(status),
    hasCompletedReport:
      status === "completed" || report?.execution_status === "completed",
    groupingPending: groupingIsLive(report),
    recordedAt: report?.recorded_at ?? null,
    errorMessage: raw?.error_message ?? null,
    cost: cost && {
      status: cost.status,
      credits: cost.credits ?? null,
      creditsMax: cost.credits_max ?? null,
      callsCount: cost.calls_count ?? 0,
      alreadyRun: Boolean(cost.already_run),
    },
    scoringWarning: scoringWarning && {
      kind: scoringWarning.kind,
      affectedCallIds: scoringWarning.affected_call_ids ?? [],
      affectedCallCount: scoringWarning.affected_call_count ?? 0,
      affectedGoals: scoringWarning.affected_goals ?? [],
      message: scoringWarning.message,
      estimatedRegradeCredits: scoringWarning.estimated_regrade_credits ?? null,
      regradeCallCount: scoringWarning.regrade_call_count ?? 0,
    },
    summary: summary && {
      measuredCalls: summary.measured_call_count,
      brokenGoals: summary.broken_goal_count,
      brokenCalls: summary.broken_call_count,
    },
    goals: (raw?.goals ?? []).map((goal) => ({
      goal: goal.goal,
      label: goal.label,
      criteria: goal.criteria,
      expected: passWhen(goal.criteria),
      brokenCallIds: goal.broken_call_ids ?? [],
      testedCalls: goal.tested_call_count,
      ways: (goal.ways ?? []).map(mapWay),
      unexplainedCallIds: goal.unexplained_call_ids ?? [],
    })),
    oneOffs: (raw?.one_offs ?? []).map(mapWay),
    // Issues Omega saw on goals the run's evals passed: never counted as broken
    // goals or one-offs, listed apart so a lenient eval is visible.
    evalDisagreements: (raw?.eval_disagreements ?? []).map(mapWay),
  };
}

const CALL_ID =
  /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi;

/**
 * Omega cites calls by id inside its prose. Swap each id for the call's
 * scenario label so a one-off never shows a raw uuid.
 *
 * @param {ReturnType<typeof mapDebugAnalysis>} analysis
 * @param {Array<{ id: string, scenario: string }>} calls  Rows of `useRunCalls`.
 */
export function withCallContext(analysis, calls = []) {
  const byId = new Map(
    calls.map((call) => [String(call.id).toLowerCase(), call]),
  );
  const label = (text) =>
    String(text || "").replace(CALL_ID, (id) => {
      const call = byId.get(id.toLowerCase());
      return call?.scenario ? `"${call.scenario}"` : `${id.slice(0, 8)}…`;
    });
  return {
    ...analysis,
    oneOffs: analysis.oneOffs.map((way) => ({
      ...way,
      title: label(way.title),
    })),
    evalDisagreements: (analysis.evalDisagreements ?? []).map((way) => ({
      ...way,
      title: label(way.title),
    })),
  };
}

/**
 * @param {?string} executionId
 * @param {{ poll?: boolean }} [options]
 */
export function useDebugAnalysis(executionId, { poll = true } = {}) {
  const queryClient = useQueryClient();
  const queryKey = ["debug-analysis", executionId];
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: !!executionId && poll,
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.DEBUG_ANALYSIS &&
      event.test_execution_id === String(executionId),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey });
    },
  });
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      axios
        .get(endpoints.testExecutions.debugAnalysis(executionId), { signal })
        .then((res) => res.data),
    enabled: !!executionId,
    refetchIntervalInBackground: false,
    // Findings arrive with the report; clusters land after grouping, so keep
    // polling while the caller wants live updates until both have settled.
    refetchInterval: (queryState) => {
      if (!poll) return false;
      const data = queryState?.state?.data;
      const active =
        DEBUG_ANALYSIS_WORKING_STATES.includes(data?.status) ||
        groupingIsLive(data?.report);
      return fallbackRefetchInterval(queryState, {
        active,
        baseMs: MIN_FALLBACK_POLL_MS,
        signature: `${data?.status ?? ""}|${data?.report?.grouping_status ?? ""}|${data?.goals?.length ?? 0}`,
      });
    },
    refetchOnWindowFocus: false,
    // Read-only background tooltip fetch fails open; DiagnosisPane renders loadError inline.
    meta: { errorHandled: true },
  });

  const requestMutation = useMutation({
    mutationFn: ({ force = false } = {}) => {
      const url = endpoints.testExecutions.debugAnalysis(executionId);
      // The route's contract is an explicit empty object, not a missing body.
      const req = force
        ? axios.post(url, {}, { params: { force: "true" } })
        : axios.post(url, {});
      return req.then((res) => res.data);
    },
    // A read still on its way (a reopen re-enables the query) was sent before
    // this request; if it landed after, it would overwrite the new status.
    onMutate: () => queryClient.cancelQueries({ queryKey }),
    onSuccess: (data) => queryClient.setQueryData(queryKey, data),
    // A refusal means the header's counts were stale; read them again.
    onError: (error) => {
      if (DEBUG_FAILURES_REFUSALS[error?.code]) {
        queryClient.invalidateQueries({ queryKey: runResultsKey(executionId) });
      }
    },
    // The drawer shows every refusal and failure itself; no second, global toast.
    meta: { errorHandled: true },
  });

  const analysis = useMemo(() => mapDebugAnalysis(query.data), [query.data]);

  return {
    analysis,
    isLoading: !!executionId && query.isPending,
    loadError: query.error,
    refetch: query.refetch,
    request: () => requestMutation.mutate({ force: false }),
    rerun: () => requestMutation.mutate({ force: true }),
    resetRequest: requestMutation.reset,
    isRequesting: requestMutation.isPending,
    requestError: requestMutation.error,
  };
}
