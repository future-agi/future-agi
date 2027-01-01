import { useCallback, useMemo, useRef } from "react";
import {
  keepPreviousData,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import {
  simulateV3CallExecutionWorkers,
  simulateV3TestExecutionTrialRoutes,
} from "src/generated/api-contracts/api";
import { MIN_CONNECTED_CALLS } from "src/api/simulate-environments/debugFailuresRule";
import useKpis from "src/hooks/useKpis";
import { extractKpis } from "src/api/simulate-environments/runKpis";
import { normalizeEvalResult } from "src/utils/evalResult";
import {
  ACTIVE_EXECUTION_STATUSES,
  RUN_STOP_STATUS,
  SCORING_STATUS,
  STOPPABLE_EXECUTION_STATUSES,
  TRIAL_UNDER_WAY,
  runColor,
  runStateFor,
} from "src/api/simulate-environments/runLifecycle";
import {
  sanitizeToolPayload,
  sanitizeTranscriptDetailed,
} from "src/api/simulate-environments/transcriptSanitize";
import {
  fetchRunCalls,
  refetchWaitingRunOnMount,
  runSummaryKey,
  runUpdateMatches,
} from "./runCalls";
import { scenarioCountsOf } from "./runs";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

const SETTLED_STOP_STATUSES = new Set([
  RUN_STOP_STATUS.CONFIRMED,
  RUN_STOP_STATUS.UNCONFIRMED,
  RUN_STOP_STATUS.CLEANUP_FAILED,
]);

const isExecutionStopSettled = (execution) =>
  execution?.status === "cancelling" &&
  SETTLED_STOP_STATUSES.has(execution?.stop?.status);

/**
 * The run/execution DETAIL data source.
 *
 * The run views consume fixed `identity` and `stats` view models. The active
 * hook builds them from the isolated v3 run-results contract; the pure legacy
 * adapters remain exported for their existing compatibility tests.
 */

/**
 * @typedef {Object} RunIdentity
 * @property {string} id            The execution id.
 * @property {string} executionId   Same as `id` (routing convenience).
 * @property {?number} ordinal      "Run N" — stamped from newest-first order; null on check runs.
 * @property {string} letter        `String(ordinal)`; the identity-chip glyph.
 * @property {string} color         Ordinal-keyed identity colour (hex).
 * @property {?string} name         The environment name (from `envName` opt).
 * @property {?string} agentVersion Agent version the run was recorded against.
 * @property {?string} startedAt    ISO start time.
 * @property {?string} finishedAt   ISO finish time — GAP: the executions row
 *                                   carries no end time, so this is null.
 * @property {"passed"|"failed"|"running"|"cancelling"|"cancelled"} status  Run-level outcome.
 * @property {?string} executionStatus  The execution's own status
 *                                   (`completed`, `evaluating`, …).
 * @property {string} runState      Execution lifecycle shared with the runs list.
 * @property {?{id: string, label: string, source_execution_id?: ?string}} fixRun  The fix that started this
 *                                   check run; null on the user's own runs.
 */

/**
 * @typedef {Object} RunStats
 * @property {number} total         Calls/chats run (`kpis.total_calls`).
 * @property {number} passed        `total - failed`.
 * @property {number} failed        `kpis.failed_calls`.
 * @property {?number} completed    `kpis.completed_calls`, both modalities;
 *                                  null while the KPIs haven't loaded or the
 *                                  field is absent — never 0, never `total`.
 * @property {?number} passRate     0–100 from the run's row; null when unscored.
 * @property {?number} durationS    Total wall-clock seconds (`total_duration`).
 * @property {?number} avgDurationMs Mean per-call duration in ms (derived).
 * @property {?number} avgScore     `kpis.avg_score` (0–100), null if absent.
 * @property {?number} csat         `kpis.avg_csat_score`, null if absent.
 * @property {?number} avgTurnCount `kpis.avg_turn_count`, null if absent.
 * @property {?number} connectedPct `kpis.calls_connected_percentage`.
 * @property {?number} connected    Calls that connected (`execution.connected_calls`),
 *                                  the count Debug failures needs; null if absent.
 * @property {?string} agentType    `kpis.agent_type` ("voice"|"text") — the
 *                                  run-level voice-vs-chat signal the call drawer
 *                                  falls back to when a row omits its own type.
 * @property {?number} tokens       GAP: no run-level token total in kpis → null.
 * @property {?number} cost         GAP: no run-level cost in kpis → null.
 * @property {Object<string, number>} scores  {evalId: 0–100} from kpis eval
 *                                  metrics (the per-call table's columns).
 * @property {number} measured      Calls that produced a verdict (= total).
 * @property {number} unmeasured    0 — no per-call verdict feed at run level.
 * @property {number} flaky         0 — GAP: no flaky signal in kpis.
 * @property {number} dropped       0 — GAP: no dropped-scenario signal.
 */

/**
 * Builds the identity chip / header view-model from one mapped execution row.
 * Pure.
 * @param {Object} row     A row from `mapExecutions` (carries `ordinal`).
 * @param {?string} envName The environment name for the sub-line.
 * @returns {?RunIdentity}
 */
export function buildRunIdentity(row, envName = null) {
  if (!row) return null;
  const ordinal = row.ordinal ?? null;
  return {
    id: row.id,
    executionId: row.executionId,
    ordinal,
    runNumber: row.runNumber ?? row.run_number ?? ordinal,
    letter: ordinal != null ? String(ordinal) : "R",
    color: runColor(ordinal ?? 1),
    name: envName,
    agentVersion: row.agentVersion ?? null,
    startedAt: row.startedAt ?? null,
    finishedAt: row.finishedAt ?? null,
    status: row.status,
    runState: row.runState,
    capacityQueue: row.capacityQueue ?? null,
    scenarioIds: row.scenarioIds ?? [],
    trials: row.trials ?? 1,
  };
}

/**
 * Builds the run-level stats view-model from the real kpis + performance
 * summary payloads, falling back to the executions row for the call counts.
 * Pure.
 * @param {?Object} kpis The `test-executions/{id}/kpis/` payload.
 * @param {?Object} row  The mapped executions row (count fallback).
 * @returns {RunStats}
 */
export function buildRunStats(kpis, row) {
  const total = row?.hasOutcomes
    ? row.total
    : kpis?.total_calls ?? row?.total ?? 0;
  const failed = row?.hasOutcomes
    ? row.failed
    : kpis?.failed_calls ?? row?.failed ?? 0;
  const passed = row?.hasOutcomes ? row.passed : Math.max(total - failed, 0);
  const measured = row?.hasOutcomes ? row.scored : total;

  const passRate = row ? row.passRate : null;

  // `completed_calls` is its own KPI field for both modalities — not the chat
  // branch's `connected_calls` (voice's `connected_voice_calls` uses a
  // different filter, `duration_seconds > 0`), and not `total`, which counts
  // every status. Stays `null` — never `0`, never `total` — until the KPIs
  // load or on an older backend where the field is absent: "not known yet"
  // must never look like a real number.
  const completed = kpis?.completed_calls ?? null;

  const durationS = kpis?.total_duration ?? null;
  const avgDurationMs =
    durationS != null && total ? Math.round((durationS * 1000) / total) : null;

  // Eval columns for the per-call table. `extractKpis` sorts the payload's
  // numeric non-system keys into `evalMetrics`, already on a 0–100 scale (it is
  // what the product feeds straight into a LinearProgress). Semantically these
  // are per-eval AVERAGE scores rather than the designer's pass-percentage, but
  // the scale matches so the ported column renders unchanged.
  const { evalMetrics } = extractKpis(kpis || {}, kpis?.agent_type);

  return {
    total,
    passed,
    failed,
    completed,
    passRate,
    durationS,
    avgDurationMs,
    avgScore: kpis?.avg_score ?? null,
    csat: kpis?.avg_csat_score ?? null,
    avgTurnCount: kpis?.avg_turn_count ?? null,
    connectedPct: kpis?.calls_connected_percentage ?? null,
    agentType: kpis?.agent_type ?? null,
    tokens: null,
    cost: null,
    scores: { ...evalMetrics },
    measured,
    unmeasured: row?.hasOutcomes ? Math.max(total - passed - failed, 0) : 0,
    flaky: 0,
    dropped: 0,
    failedCritical: 0,
  };
}

/**
 * The run-detail header + stats hook.
 * @param {string} runTestId   The run-test id (owns the executions list).
 * @param {string} executionId The execution row to detail.
 * @param {{ envName?: string, callsShown?: boolean }} [opts]  `callsShown`:
 *   the calls table is (or is about to be) mounted, counts the whole run and
 *   feeds this read.
 * @returns {{ identity: ?RunIdentity, stats: RunStats, isLoading: boolean }}
 */
export function useRunDetail(
  runTestId,
  executionId,
  { envName, callsShown = false } = {},
) {
  const queryClient = useQueryClient();
  const summaryEnabled = !!executionId && !callsShown;
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: summaryEnabled,
    matches: (event) => runUpdateMatches(event, queryClient, executionId),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: runSummaryKey(executionId) });
    },
  });
  const query = useQuery({
    queryKey: runSummaryKey(executionId),
    queryFn: async ({ signal }) => {
      const data = await fetchRunCalls(
        executionId,
        { page: 1, page_size: 1 },
        { signal },
      );
      // A later request's snapshot landed while this one was in flight.
      const current = queryClient.getQueryData(runSummaryKey(executionId));
      return current?.requestedAt > data.requestedAt ? current : data;
    },
    // The calls table's own polls keep this fresh while it feeds it.
    enabled: summaryEnabled,
    refetchOnMount: refetchWaitingRunOnMount,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    // Like the calls table, a finished run is read again while calls are scoring.
    refetchInterval: (queryState) => {
      const active =
        (ACTIVE_EXECUTION_STATUSES.has(
          queryState.state.data?.execution?.status,
        ) &&
          !isExecutionStopSettled(queryState.state.data?.execution)) ||
        queryState.state.data?.summary?.scoring?.pending > 0;
      // With the socket up too, as the calls table: not every change to a run
      // sends an event, and an Epoch's check run sends almost none.
      if (connected && active) return MIN_FALLBACK_POLL_MS;
      return fallbackRefetchInterval(queryState, {
        active,
        baseMs: MIN_FALLBACK_POLL_MS,
      });
    },
    staleTime: 1000 * 60 * 5,
  });
  const execution = query.data?.execution;
  const summary = execution?.summary;
  const liveWebMetrics = query.data?.summary?.live_web_metrics ?? null;
  // Whether any call recorded step trajectories (the RLDS and SFT exports'
  // data); null until the server says.
  const hasStepTrajectories =
    query.data?.summary?.has_step_trajectories ?? null;
  const { data: kpis } = useKpis(executionId, {
    enabled:
      !!execution &&
      !ACTIVE_EXECUTION_STATUSES.has(execution.status) &&
      execution.connected_calls >= MIN_CONNECTED_CALLS,
  });
  const scoringPending = query.data?.summary?.scoring?.pending > 0;
  const identity = useMemo(() => {
    if (!execution) return null;
    const ordinal = execution.ordinal ?? null;
    const totalCalls = summary?.total ?? 0;
    const outcomes = summary?.outcomes || {};
    const liveCalls = (outcomes.queued ?? 0) + (outcomes.in_progress ?? 0);
    const terminalCalls =
      (outcomes.passed ?? 0) +
      (outcomes.failed ?? 0) +
      (outcomes.inconclusive ?? 0) +
      (outcomes.no_score ?? 0) +
      (outcomes.error ?? 0) +
      (outcomes.cancelled ?? 0);
    const waitingForCapacity =
      execution.capacity_queue?.state === "waiting_for_capacity";
    // Safety net: if every counted call has ended and none are live/in-flight,
    // never show a stale "Queued" status or an active Stop button.
    const allCallsEnded =
      totalCalls > 0 && liveCalls === 0 && terminalCalls >= totalCalls;
    const staleQueued =
      !waitingForCapacity &&
      allCallsEnded &&
      (execution.status === "pending" || execution.status === "queued");
    const runStateStatus = staleQueued
      ? scoringPending
        ? "evaluating"
        : "completed"
      : execution.status;
    return {
      id: execution.id,
      executionId: execution.id,
      ordinal,
      runNumber: execution.run_number ?? ordinal,
      letter: ordinal != null ? String(ordinal) : "R",
      color: runColor(ordinal ?? 1),
      name: envName ?? null,
      agentVersion: execution.agent_version ?? null,
      startedAt: execution.started_at ?? null,
      completedAt: execution.completed_at ?? null,
      evalsUpdatedAt: execution.evals_updated_at ?? null,
      status:
        execution.status === "cancelling"
          ? isExecutionStopSettled(execution)
            ? "cancelled"
            : "cancelling"
          : staleQueued
            ? summary?.outcomes?.passed > 0
              ? "passed"
              : "failed"
            : ACTIVE_EXECUTION_STATUSES.has(execution.status)
              ? "running"
              : execution.status === "failed"
                ? "failed"
                : execution.status === "cancelled"
                  ? "cancelled"
                  : summary?.outcomes?.passed > 0
                    ? "passed"
                    : "failed",
      runState: runStateFor(
        runStateStatus,
        execution.stop,
        {
          errored: summary?.outcomes?.error ?? 0,
          passed: summary?.outcomes?.passed ?? 0,
          failed: summary?.outcomes?.failed ?? 0,
          connectedCalls: execution?.connected_calls ?? 0,
        },
        execution.status_reason,
        execution.capacity_queue,
      ),
      capacityQueue: execution.capacity_queue ?? null,
      statusReason: execution.status_reason ?? null,
      stop: execution.stop ?? null,
      voice: execution.agent_type === "voice",
      stoppable:
        (waitingForCapacity || !allCallsEnded) &&
        STOPPABLE_EXECUTION_STATUSES.has(execution.status),
      // Evals can only be graded again once the execution is `completed`.
      executionStatus: execution.status ?? null,
      scoringPending,
      scenarioIds: execution.selected_scenario_keys?.length
        ? execution.selected_scenario_keys
        : undefined,
      trials: execution.trials ?? 1,
      seed: execution.seed ?? null,
      pinnedAgentVersion: execution.pinned_agent_version ?? null,
      environmentVersion: execution.environment_version ?? null,
      suiteVersion: execution.suite_version ?? null,
      split: execution.split ?? null,
      lockedVersion: execution.locked_version ?? null,
      agentDiffers: Boolean(execution.agent_differs),
      // The run readiness the run started under, and the cases it held back.
      capabilitySnapshot: execution.capability_snapshot ?? null,
      readinessSelection: execution.readiness_selection ?? null,
      // Said by the server when the run replayed a build without its environment's actors.
      buildNotice: execution.build_notice ?? null,
      // A fix's check run: `{ id, label, source_execution_id }` of the fix that started it, else null.
      fixRun: execution.fix_run ?? null,
      // Must-pass cases this run failed, by name.
      mustPassFailed: Array.isArray(execution.must_pass_failed)
        ? execution.must_pass_failed
        : [],
      // How far an interrupted run got and whether it can resume; null when the
      // backend does not say.
      resume: execution.resume
        ? {
            resumable: Boolean(execution.resume.resumable),
            finished: execution.resume.finished ?? null,
            unfinished: execution.resume.unfinished ?? null,
            history: execution.resume.history ?? [],
          }
        : null,
      // List-rate run cost summary (running, provisional or final), limit state,
      // and late-usage adjustment; null when not applicable.
      cost: execution.cost ?? null,
      // Re-gradable eval changes or tool-call evaluation turned on since this
      // run was graded; null when nothing changed or the run can't be re-graded.
      regradeAvailable: execution.regrade_available
        ? {
            changedEvals: execution.regrade_available.changed_evals ?? [],
            toolEvaluationAdded: Boolean(
              execution.regrade_available.tool_evaluation_added,
            ),
            regradeCallCount:
              execution.regrade_available.regrade_call_count ?? 0,
            scenarioCount: execution.regrade_available.scenario_count ?? 0,
            estimatedCredits:
              execution.regrade_available.estimated_credits ?? null,
          }
        : null,
    };
  }, [execution, envName, summary, scoringPending]);
  const stats = useMemo(
    () => ({
      // The run's scenarios, as its Test runs table and chips count them; its
      // calls from a server that only counts calls.
      total: execution?.scenarios_total ?? summary?.total ?? 0,
      calls: summary?.total ?? 0,
      scenarioCounts: scenarioCountsOf(execution),
      passed: summary?.outcomes?.passed ?? 0,
      failed:
        (summary?.outcomes?.failed ?? 0) + (summary?.outcomes?.error ?? 0),
      passRate: summary?.pass_rate ?? 0,
      durationS: summary?.duration?.average ?? null,
      avgDurationMs:
        summary?.duration?.average != null
          ? summary.duration.average * 1000
          : null,
      avgScore: null,
      csat: null,
      avgTurnCount: null,
      connectedPct: null,
      connected: execution?.connected_calls ?? null,
      failingCalls: kpis?.failing_calls ?? null,
      agentType: execution?.agent_type ?? null,
      tokens: summary?.tokens?.total_value ?? null,
      cost:
        summary?.cost_cents?.total_value != null
          ? summary.cost_cents.total_value / 100
          : null,
      scores: {},
      measured: summary?.measured ?? 0,
      unmeasured: summary?.outcomes?.inconclusive ?? 0,
      flaky: 0,
      dropped: 0,
      failedCritical: 0,
      liveWebMetrics,
    }),
    [execution, summary, kpis, liveWebMetrics],
  );

  const isLoading = !!executionId && query.isPending;

  return {
    identity,
    stats,
    liveWebMetrics,
    hasStepTrajectories,
    isLoading,
    error: query.error,
  };
}

/**
 * @typedef {Object} RunTask
 * A single row of the per-call table (Phase 2). Sourced from
 * `testExecutions.list(executionId)`.
 * @property {string} id           Call-execution id (opens the call drawer).
 * @property {string} scenario     Scenario / task name.
 * @property {Array<{ name: string, passed: ?boolean }>} subGoalResults
 * @property {?string} persona     Simulated-user persona label.
 * @property {"queued"|"in_progress"|"passed"|"failed"|"error"|"cancelled"|"inconclusive"|"no_score"} status
 * @property {?string} harnessOutcomeStatus Authoritative sealed trial verdict.
 * @property {?string} executionStatus Transport lifecycle status; kept separate.
 * @property {boolean} critical    Whether the scenario is a release blocker.
 * @property {?number} csat        Per-call CSAT, on the product's 0–10 scale
 *                                 (`overall_score`); null when absent.
 * @property {?string} scoringStatus The call's overall scoring state.
 * @property {?string} csatStatus  CSAT's scoring state.
 * @property {?string} csatReason  Why CSAT failed, timed out or was skipped.
 * @property {?number} turns       Turn count.
 * @property {?number} latencyMs   Mean latency, ms.
 * @property {?number} stopLatencyMs Mean stop time after interruption, ms.
 * @property {?number} aiInterruptions AI interruption count.
 * @property {?number} tokens      Token total.
 * @property {?number} durationMs  Call duration, ms.
 * @property {?string} simulationCallType  "voice" | "text" — routes the call
 *                                 drawer to the voice vs chat branch.
 * @property {?string} provider    Call provider (vapi/retell/livekit/…).
 * @property {Array<{ id: string, name: string, score: number, passed: boolean,
 *   threshold?: number }>} evalResults  Per-eval cells for this call.
 */

/**
 * @typedef {Object} TraceColumn
 * A per-call table column descriptor (mirrors the designer's TraceTable).
 * @property {string} key       Stable column key.
 * @property {string} label     Header label.
 * @property {boolean} defaultOn Whether shown by default.
 * @property {number} [width]    Fixed width, px.
 * @property {string} [group]    Column-group heading.
 */

// The per-call table data source (Phase 2). Implemented in `runCalls.js` against
// the product's real `testExecutions.list` payload; re-exported here so callers
// keep importing the run-detail data hooks from one module.
export { useRunCalls, mapCallRow, buildTraceColumns } from "./runCalls";

// The Debug-failures data sources: Omega's execution-scoped diagnosis and the
// past-optimization runs list. Re-exported so callers import every run-detail
// data hook from one module.
export {
  useDebugAnalysis,
  mapDebugAnalysis,
  withCallContext,
  DEBUG_ANALYSIS_WORKING_STATES,
} from "./debugAnalysis";
export { useOptimizationRuns, mapOptimizationRuns } from "./optimizer";

/**
 * @typedef {Object} CallDetail
 * The call drawer view-model (Phase 3). Sourced from the REAL
 * `testExecutions.callDetail(callExecId)` = `GET /simulate/call-executions/{id}/`
 * (`CallExecutionDetailSerializer`).
 * @property {string} id
 * @property {"voice"|"chat"} type   Modality — `simulation_call_type`.
 * @property {?string} direction     "Inbound"|"Outbound" (`call_type`); voice only.
 * @property {?string} phone         `phone_number`.
 * @property {?string} provider      `provider`.
 * @property {?string} providerLabel `provider_label`: the provider's display name.
 * @property {?number} durationS     `duration` (seconds).
 * @property {Array<{ role: "agent"|"customer"|string, text: string,
 *   thinking?: string, at: ?number, toolCalls: unknown }>} turns  From
 *   `transcript` (voice `CallTranscriptSerializer`, chat
 *   `ChatMessageSerializer`); `thinking` is a message's reasoning, if any.
 * @property {{ turnCount: ?number, latencyMs: ?number, userPct: ?number,
 *   aiPct: ?number, words: number, silenceS: ?number, ttfwMs: ?number,
 *   toolCalls: number }} stats  `silenceS` has no backend field (GAP); `ttfwMs` comes from `ttfw_ms`.
 * @property {?number} tokens        `total_tokens` (null for most voice runs).
 * @property {?number} cost          Dollars from `cost_cents` (null when absent).
 * @property {?string} summary       `call_summary`.
 * @property {Object<string,string>} recordings  `recordings` map (voice audio).
 * @property {Array<{ id: string, name: string, score: ?number,
 *   passed: ?boolean, reason: string, removed: boolean }>} evalResults  From
 *   `eval_metrics`; `removed` is true for a verdict whose eval was removed.
 */

// Normalise a transcript/chat role to the two the drawer paints. Voice
// `speaker_role` and chat `role` share the same vocabulary
// (user|assistant|system|tool_calls|tool_call_result|unknown); the assistant is
// the agent under test, the user is the simulated customer. Other roles pass
// through so a system/tool row is never silently mislabelled as a speaker.
function normalizeRole(role) {
  const r = String(role || "").toLowerCase();
  if (r === "assistant" || r === "agent" || r === "bot") return "agent";
  if (r === "user" || r === "customer" || r === "human") return "customer";
  return r;
}

// Tool arguments and results, with leaked reasoning signatures and Python
// message reprs taken out.
const displayJson = (value) => sanitizeToolPayload(value);

const finiteNumber = (value) => {
  if (typeof value !== "number" && typeof value !== "string") return null;
  if (typeof value === "string" && !value.trim()) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
};

// Explicit relative offsets can legitimately be zero. Harness `at` is an epoch
// timestamp, with zero meaning unknown, so it must not be read as an offset.
function relativeTime(row, end = false) {
  // The serializer uses null (and stored end_time_ms=0) for unknown ends.
  if (end && row.end_time_seconds === null) return null;
  const seconds = end
    ? [row.end_time_seconds, row.completed_at_seconds]
    : [row.start_time_seconds, row.started_at_seconds];
  for (const value of seconds) {
    const number = finiteNumber(value);
    if (number != null) return number;
  }
  const milliseconds = finiteNumber(end ? row.end_time_ms : row.start_time_ms);
  if (end && milliseconds <= 0) return null;
  return milliseconds == null ? null : milliseconds / 1000;
}

const ACTOR_OUTCOMES = {
  committed: "Committed",
  refused: "Refused",
  faulted: "Failed",
  duplicate: "Duplicate",
  not_recorded: "Outcome not recorded",
};
// Null for the agent's own call.
const worldAction = (call) =>
  call.kind === "world_actor_action"
    ? {
        name: call.actor_name,
        role: call.actor_role,
        outcome: ACTOR_OUTCOMES[call.outcome] ?? ACTOR_OUTCOMES.not_recorded,
      }
    : null;

/** @param {import("src/generated/api-contracts/api.schemas").SimulateRunV3FunctionCallApi[]} calls */
export function functionCallTranscriptRows(calls = []) {
  return (Array.isArray(calls) ? calls : []).map((call, index) => {
    const duration = call.duration_ms ?? call.durationMs;
    const name = call.name || call.function?.name || "tool";
    const actor = worldAction(call);
    const heading = actor
      ? [actor.outcome, name].filter(Boolean).join(" · ")
      : `Function call · ${name}${duration != null ? ` · ${duration}ms` : ""}`;
    const args = call.arguments ?? call.function?.arguments;
    const result = call.result ?? call.output;
    return {
      id: call.id || `function-call-${index}`,
      speaker_role: actor ? "world_actor" : "tool",
      speaker_name: actor?.name,
      actor_role: actor?.role,
      content: [
        heading,
        args != null ? `→ args: ${displayJson(args)}` : null,
        result != null ? `← result: ${displayJson(result)}` : null,
        actor && call.error ? `× error: ${call.error}` : null,
      ]
        .filter(Boolean)
        .join("\n"),
      start_time_seconds: relativeTime(call),
      observed_start_time_ms: call.observed_start_time_ms,
      end_time_seconds: relativeTime(call, true),
      tool_calls: actor ? null : [call],
      tool_label: actor ? null : call.tool_label,
    };
  });
}

function toolCallSummary(calls = []) {
  return calls
    .map((call) => {
      const name = call?.name || call?.function?.name || "tool";
      const args = call?.arguments ?? call?.function?.arguments;
      return args != null
        ? `Function call · ${name}\n→ args: ${displayJson(args)}`
        : `Function call · ${name}`;
    })
    .join("\n");
}

const SANITIZED_ROLE = { agent: "assistant", customer: "user" };

// One stored turn as display rows. A turn whose content is a Python message
// repr or a list of reasoning/text/tool blocks becomes one row per message,
// with the reasoning kept apart from the reply and its signature dropped. A
// turn that held only redacted reasoning yields no row, never the ciphertext.
// Voice rows have no reasoning pane: a reasoning-only message is skipped and
// a tool-only message reads as its calls.
function sanitizedTurnRows(turn, { voice }) {
  const start = relativeTime(turn);
  const end = relativeTime(turn, true);
  const { handled, messages } = sanitizeTranscriptDetailed(turn?.content);
  if (!handled) {
    return [{ ...turn, start_time_seconds: start, end_time_seconds: end }];
  }
  return messages.flatMap((entry, idx) => {
    const toolCalls = [
      ...(idx === 0 && Array.isArray(turn.tool_calls) ? turn.tool_calls : []),
      ...(entry.toolCalls || []),
    ];
    let content = entry.text;
    if (voice && !content) {
      if (!toolCalls.length) return [];
      content = toolCallSummary(toolCalls);
    }
    return [
      {
        ...turn,
        id: idx === 0 ? turn.id : `${turn.id || "turn"}-${idx}`,
        speaker_role:
          SANITIZED_ROLE[entry.role] || entry.role || turn.speaker_role,
        content,
        ...(entry.thinking && !voice ? { thinking: entry.thinking } : {}),
        ...(entry.toolName && !turn.tool_label
          ? { tool_label: `Tool result · ${entry.toolName}` }
          : {}),
        ...(toolCalls.length ? { tool_calls: toolCalls } : {}),
        start_time_seconds: start,
        end_time_seconds: end,
      },
    ];
  });
}

function transcriptRows(raw, { voice }) {
  const transcript = Array.isArray(raw?.transcript) ? raw.transcript : [];
  // A row split out of a stored turn sorts as that turn did, so the rows of
  // one turn stay together and in their own order.
  const sortRole = new Map();
  const turnRows = transcript.flatMap((turn) =>
    sanitizedTurnRows(turn, { voice }).map((row) => {
      sortRole.set(row, turn?.speaker_role);
      return row;
    }),
  );
  const roleOf = (row) =>
    sortRole.has(row) ? sortRole.get(row) : row.speaker_role;
  // The shown start is kept inside the call, so rows from after its end share
  // one; the observed start still tells which came first.
  const placedAt = (row) => {
    const observed = finiteNumber(row.observed_start_time_ms);
    return observed == null ? row.start_time_seconds : observed / 1000;
  };
  return [...turnRows, ...functionCallTranscriptRows(raw?.function_calls)].sort(
    (a, b) => {
      const startA = placedAt(a);
      const startB = placedAt(b);
      if (startA == null) return startB == null ? 0 : 1;
      if (startB == null) return -1;
      // The agent's tool call carries the start of the turn whose reply reports
      // its result, so on a tie it goes first.
      return (
        startA - startB ||
        Number(roleOf(a) !== "tool") - Number(roleOf(b) !== "tool")
      );
    },
  );
}

/** One stable timeline shared by the voice drawer, the voice compare column
 * and the shared call view. */
export function callTranscript(raw) {
  return transcriptRows(raw, { voice: true });
}

// One eval cell from an `eval_metrics[evalId]` entry, reusing the product's
// `normalizeEvalResult` (the same path `runCalls` uses for the table). Pending /
// skipped / errored evals carry no verdict (`passed: null`) so they never feed
// the failed-eval banner.
// The `evaluations[]` statuses of an eval that has no verdict to show.
const UNSCORED_EVAL_STATUSES = new Set([
  SCORING_STATUS.PENDING,
  SCORING_STATUS.FAILED,
  SCORING_STATUS.TIMED_OUT,
  SCORING_STATUS.SKIPPED,
]);

/**
 * Puts each unscored eval's current state from the v3 `evaluations[]` list onto
 * its stored `eval_metrics` row, adding the row when there is none, so the
 * drawers can say an eval is pending, failed, timed out or skipped instead of
 * leaving it out. A stored row can hold an earlier grade's verdict, error flag
 * and reason, so all of those come from the current entry. Scored evals keep
 * their stored row as is.
 * @param {?Object} evalMetrics  `eval_metrics`, keyed by eval config id.
 * @param {?Array} evaluations   The call's `evaluations[]`.
 * @returns {?Object}
 */
export function withScoringStatus(evalMetrics, evaluations) {
  const unscored = (Array.isArray(evaluations) ? evaluations : []).filter(
    (e) => e?.id && UNSCORED_EVAL_STATUSES.has(e.status),
  );
  if (!unscored.length) return evalMetrics;
  const merged = { ...evalMetrics };
  unscored.forEach((e) => {
    const stored = merged[e.id] ?? {};
    merged[e.id] = {
      ...stored,
      name: stored.name || e.name,
      status: e.status,
      value: e.value ?? null,
      reason: e.reason || "",
      error: e.status === SCORING_STATUS.FAILED,
      skipped: e.status === SCORING_STATUS.SKIPPED,
    };
  });
  return merged;
}

function callEvalResult(evalId, data, canonical) {
  if (!data || typeof data !== "object") return null;
  const norm = normalizeEvalResult(data.value, data.type);
  // An empty row is shown only when it carries a scoring status that explains
  // it; a bare `{}` (or an errored row with no value) has no cell to show.
  if (
    !canonical &&
    norm.kind === "empty" &&
    !UNSCORED_EVAL_STATUSES.has(data.status)
  )
    return null;
  const inertStatus =
    data.status === "pending" ||
    data.status === "skipped" ||
    data.skipped ||
    data.error;

  const to01 = (n) => (n == null ? null : n <= 1 ? n : n / 100);
  let score = null;
  let passed = null;
  if (norm.kind === "score") {
    score = to01(norm.score);
    passed = inertStatus || score == null ? null : score >= 0.5;
  } else if (norm.kind === "passfail") {
    passed = inertStatus ? null : norm.pass;
    score = norm.pass == null ? null : norm.pass ? 1 : 0;
  } else if (norm.kind === "choices") {
    score = to01(norm.score);
  }

  return {
    id: evalId,
    eval_config_id: data.id || evalId,
    name: data.name || evalId,
    // Only infer a legacy verdict when the server omitted the field. A null
    // score or verdict is a result in its own right, not a fallback signal.
    score: canonical && "score" in canonical ? canonical.score : score,
    passed: canonical && "passed" in canonical ? canonical.passed : passed,
    reason: canonical?.reason ?? data.reason ?? "",
    output_type: data.type,
    status: canonical && "status" in canonical ? canonical.status : data.status,
    required: canonical?.required,
    optional: canonical?.optional,
    passThreshold: canonical?.pass_threshold,
    error: data.error === true,
    skipped: data.skipped === true || data.status === "skipped",
    template_type: data.template_type,
    error_localizer: data.error_localizer === true,
    error_analysis: data.error_analysis,
    error_localizer_status: data.error_localizer_status,
    error_localizer_message: data.error_localizer_message,
    selected_input_key: data.selected_input_key,
    datapoint: {
      selectedInputKey: data.selected_input_key,
      selected_input_key: data.selected_input_key,
      inputData: data.input_data,
      input_data: data.input_data,
      inputTypes: data.input_types,
      input_types: data.input_types,
    },
    // A removed eval's verdict is still returned, carrying `removed: true` —
    // never hidden or rewritten; the drawer marks it.
    removed: data.removed === true,
  };
}

// A transcript row's text. Voice rows carry a string; a hosted chat row's
// `content` is a list of OpenAI-style `{role, content}` parts (strings or
// `{text}` also occur). Always returns a string.
function messageText(content, include) {
  if (content == null) return "";
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => messageText(part, include))
      .filter(Boolean)
      .join("\n");
  }
  if (typeof content === "object") {
    if (include && !include(content)) return "";
    return messageText(content.content ?? content.text ?? "", include);
  }
  return String(content);
}

const NON_CONVERSATION_ROLES = new Set([
  "tool",
  "tool_calls",
  "tool_call_result",
  "function",
  "world_actor",
  "system",
]);

const NON_CONVERSATION_CONTENT_KINDS = new Set([
  "tool_calls",
  "tool_call_result",
  "system",
]);

function isConversationPart(part) {
  return (
    !NON_CONVERSATION_CONTENT_KINDS.has(
      String(part.kind || "").toLowerCase(),
    ) && !NON_CONVERSATION_ROLES.has(String(part.role || "").toLowerCase())
  );
}

// What was said in a stored turn's content: message reprs unwrapped, and
// reasoning, tool and system parts left out.
function conversationText(content) {
  if (content == null) return "";
  if (typeof content === "string") {
    const { handled, messages } = sanitizeTranscriptDetailed(content);
    if (!handled) return content;
    return messages
      .filter((entry) => !NON_CONVERSATION_ROLES.has(entry.role || ""))
      .map((entry) => entry.text)
      .filter(Boolean)
      .join("\n");
  }
  if (Array.isArray(content)) {
    return content.map(conversationText).filter(Boolean).join("\n");
  }
  if (typeof content === "object") {
    if (!isConversationPart(content)) return "";
    return conversationText(content.content ?? content.text ?? "");
  }
  return String(content);
}

/**
 * Maps one raw `call-executions/{id}/` payload → a `CallDetail`. Pure and
 * exported for unit tests.
 * @param {?Object} raw
 * @returns {?CallDetail}
 */
export function mapCallDetail(raw) {
  if (!raw) return null;

  const isChat = raw.simulation_call_type === "text";
  // The chat rows keep each message's reasoning for the transcript's
  // "Show reasoning" toggle.
  const rows = transcriptRows(raw, { voice: false });
  const turns = rows.map((row) => ({
    role: normalizeRole(row.speaker_role),
    speakerName: row.speaker_name || "",
    actorId: row.actor_id || "",
    actorRole: row.actor_role || "",
    channel: row.channel || "",
    text: messageText(row.content),
    ...(row.thinking ? { thinking: row.thinking } : {}),
    at: row.start_time_seconds ?? null,
    toolCalls: row.tool_calls ?? null,
    toolLabel: row.tool_label ?? null,
  }));

  // Counted from the stored turns, where each part still says whether it is
  // conversation; the display rows above have lost that.
  const words = (Array.isArray(raw.transcript) ? raw.transcript : []).reduce(
    (total, turn) => {
      const role = normalizeRole(turn?.speaker_role || turn?.role);
      if (NON_CONVERSATION_ROLES.has(role)) return total;
      const text = conversationText(turn?.content);
      return (
        total + (text ? text.trim().split(/\s+/).filter(Boolean).length : 0)
      );
    },
    0,
  );

  const aiPct = raw.agent_talk_percentage ?? null;
  const evalMetrics = withScoringStatus(
    raw.eval_metrics && typeof raw.eval_metrics === "object"
      ? raw.eval_metrics
      : {},
    raw.evaluations,
  );
  // A sub-goal check is the scenario's, not an eval: the evals tab skips it.
  const canonical = new Map(
    (Array.isArray(raw.evaluations) ? raw.evaluations : [])
      .filter((entry) => entry?.id)
      .map((entry) => [entry.id, entry]),
  );
  const evalResults = [
    ...new Set([...Object.keys(evalMetrics), ...canonical.keys()]),
  ]
    .filter(
      (id) => (evalMetrics[id]?.kind ?? canonical.get(id)?.kind) !== "sub_goal",
    )
    .map((id) =>
      callEvalResult(
        id,
        evalMetrics[id] ?? canonical.get(id),
        canonical.get(id),
      ),
    )
    .filter(Boolean);

  return {
    id: raw.id,
    type: isChat ? "chat" : "voice",
    direction: raw.call_type ?? null,
    phone: raw.phone_number ?? null,
    provider: raw.provider ?? null,
    providerLabel: raw.provider_label ?? null,
    providerEndReason: raw.provider_end_reason ?? null,
    mediaConnectedOffsetMs: raw.media_connected_offset_ms ?? null,
    // A chat call's `duration` is 0; `duration_seconds` is right for chat and voice.
    durationS: raw.duration_seconds ?? raw.duration ?? null,
    persona: raw.persona ?? null,
    // Absent without actors or faults.
    trial_state: raw.trial_state ?? null,
    // The attempts a rerun kept, latest first, and which attempt this call is: both counted by the server.
    earlierAttempts: raw.earlier_attempts,
    attemptNumber: raw.attempt_number,
    // The World state view shows only when the call detail says actors are on.
    actorsEnabled: raw.actors_enabled,
    // Why the platform kept no transcript and ran none of its own evals or CSAT, in the server's words.
    processingSkipReason: raw.processing_skipped
      ? raw.processing_skip_reason || null
      : null,
    // Who took part in the call, as the server says, and whether a customer did.
    participants: raw.participants,
    hasCustomer: raw.has_customer,
    turns,
    stats: {
      turnCount: raw.turn_count ?? null,
      latencyMs: raw.avg_agent_latency ?? raw.avg_latency_ms ?? null,
      aiPct,
      userPct: aiPct == null ? null : Math.round((100 - aiPct) * 10) / 10,
      words,
      // No backend field for silenceS — GAP, MockBadged in the drawer.
      silenceS: null,
      ttfwMs: raw.ttfw_ms ?? null,
      // Counted by the API, which leaves out hand-offs to other agents.
      toolCalls: raw.tool_call_count,
    },
    tokens: raw.total_tokens ?? null,
    cost: raw.cost_cents != null ? raw.cost_cents / 100 : null,
    summary: raw.call_summary ?? null,
    recordings:
      raw.recordings && typeof raw.recordings === "object"
        ? raw.recordings
        : {},
    visualEvidence: raw.visual_evidence ?? null,
    evalResults,
  };
}

/**
 * The raw v3 call-detail data source shared by the voice and chat drawers.
 * @param {?string} callExecId
 * @param {boolean} [enabled]
 * @param {Object} [options]  Extra react-query options (e.g. `retry`, `meta`).
 */
export function useCallExecutionV3Detail(callExecId, enabled = true, options) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(enabled && callExecId);
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) => {
      if (event.resource !== ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN) {
        return false;
      }
      if (event.call_execution_id) {
        return event.call_execution_id === String(callExecId);
      }
      const cached = queryClient.getQueryData([
        "simulation-call-detail-v3",
        callExecId,
      ]);
      return Boolean(
        cached?.test_execution_id &&
          event.test_execution_id === String(cached.test_execution_id),
      );
    },
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: ["simulation-call-detail-v3", callExecId],
      });
    },
  });

  return useQuery({
    ...options,
    queryKey: ["simulation-call-detail-v3", callExecId],
    queryFn: ({ signal }) =>
      axios
        .get(endpoints.runResultsV3.callDetail(callExecId), { signal })
        .then((response) => response.data),
    enabled: isEnabled,
    staleTime: 1000 * 60 * 5,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (queryState) => {
      const data = queryState.state.data;
      // An eval still being scored lands while the drawer is open.
      const isScoring = (data?.evaluations ?? []).some(
        (evaluation) => evaluation?.status === SCORING_STATUS.PENDING,
      );
      const evalMetrics = data?.eval_metrics;
      const isLocalizing =
        !!evalMetrics &&
        typeof evalMetrics === "object" &&
        Object.values(evalMetrics).some((metric) =>
          ["pending", "running"].includes(metric?.error_localizer_status),
        );
      const liveCall = ["pending", "queued", "ongoing", "analyzing"].includes(
        data?.status?.toLowerCase(),
      );
      const active =
        liveCall ||
        isScoring ||
        isLocalizing ||
        data?.csat_status === "pending" ||
        data?.scoring_status === "pending";
      // With the socket up too: a call's start, one of its several verdicts and
      // a CSAT without a score send no event.
      if (connected && active) return MIN_FALLBACK_POLL_MS;
      return fallbackRefetchInterval(queryState, {
        active,
        baseMs: MIN_FALLBACK_POLL_MS,
      });
    },
  });
}

const traceRow = (raw) => ({
  traceId: raw.trace_id,
  name: raw.name ?? null,
  startTime: raw.start_time ?? null,
  status: raw.status ?? null,
  latencyMs: raw.latency_ms ?? null,
});

/**
 * A scenario's trials in one run, lined up step by step by who asked whom (or who called which tool).
 * @param {string} testExecutionId The run.
 * @param {string} scenarioKey The scenario whose trials to line up.
 * @param {boolean} [toolCalls] Also a column for each tool called.
 * @param {?number[]} [compare] Two trial numbers to put side by side; the response's `comparison` says, row by row,
 *   whether they went the same way.
 */
export function useTrialRoutes(
  testExecutionId,
  scenarioKey,
  toolCalls = false,
  compare = null,
) {
  return useQuery({
    queryKey: [
      "simulation-trial-routes-v3",
      testExecutionId,
      scenarioKey,
      toolCalls,
      compare,
    ],
    queryFn: async ({ signal }) => {
      const response = await simulateV3TestExecutionTrialRoutes(
        testExecutionId,
        {
          scenario_key: scenarioKey,
          tool_calls: toolCalls,
          ...(compare ? { compare: compare.join(",") } : {}),
        },
        { signal },
      );
      return response.data;
    },
    enabled: !!testExecutionId && !!scenarioKey,
    // Switching tool-call columns keeps the table on screen until the new one arrives.
    placeholderData: keepPreviousData,
    // The strip says nothing when it can't read them; a call drawer must not toast about it.
    meta: { errorHandled: true },
  });
}

// The shortest wait before reading a pending worker record again.
export const READ_AGAIN_MIN_MS = MIN_FALLBACK_POLL_MS;

/**
 * How long until a pending worker record is read again; false when none is due. Never 0, which turns polling off:
 * a `next_read_at` already past (a late answer, a clock ahead of the server's) or unreadable still reads again.
 */
export const readAgainDelay = (at, now = Date.now()) => {
  if (!at) return false;
  const wait = Date.parse(at) - now;
  return Number.isFinite(wait)
    ? Math.max(wait, READ_AGAIN_MIN_MS)
    : READ_AGAIN_MIN_MS;
};

// A multi-agent call whose record is still being collected (202): the tab stays and says so until it lands.
export const COLLECTING_WORKERS = Object.freeze({ state: "collecting" });

/**
 * Which of a multi-agent app's workers did what in one call: COLLECTING_WORKERS while its record is still being
 * collected (202) for a version that declares participants, null when it has none (204) or is single-agent.
 */
export function useCallWorkers(
  callExecutionId,
  callStatus = null,
  attempt = null,
) {
  const queryClient = useQueryClient();
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: Boolean(callExecutionId),
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
      event.call_execution_id === String(callExecutionId),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: ["simulation-call-workers-v3", callExecutionId],
      });
    },
  });

  return useQuery({
    queryKey: [
      "simulation-call-workers-v3",
      callExecutionId,
      callStatus,
      attempt,
    ],
    queryFn: async ({ signal }) => {
      // An earlier attempt's record, as the rerun kept it, when one is picked.
      const response = await simulateV3CallExecutionWorkers(
        callExecutionId,
        attempt ? { attempt } : undefined,
        { signal },
      );
      const record = response.status === 200 ? response.data : null;
      return {
        record,
        // The API says when a read still due may change this answer; the tab reads again once, then.
        readAgainAt: response.data?.pending ? response.data.next_read_at : null,
        // A single-agent app's call is read too: only a declared participant makes the wait worth showing.
        participantsDeclared: response.data?.participants_declared === true,
      };
    },
    select: (read) =>
      read.record ??
      (read.readAgainAt && read.participantsDeclared
        ? COLLECTING_WORKERS
        : null),
    // A status change re-reads the same call: its record stays shown meanwhile, never another call's or attempt's.
    // A call that is under way again after it ended was rerun in place (same id, no attempt id): a new attempt.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[1] === callExecutionId &&
      previousQuery?.queryKey[3] === attempt &&
      !(
        TRIAL_UNDER_WAY.has(callStatus) &&
        !TRIAL_UNDER_WAY.has(previousQuery?.queryKey[2])
      )
        ? previous
        : undefined,
    enabled: !!callExecutionId,
    retry: false,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    // The panel says so inline; this tab must not toast about a call the user isn't looking at.
    meta: { errorHandled: true },
    refetchInterval: (queryState) => {
      if (queryState.state.error) return false;
      const waitMs = readAgainDelay(queryState.state.data?.readAgainAt);
      // With the socket up too: a read that finds no record sends no event.
      if (connected && waitMs !== false) return waitMs;
      return fallbackRefetchInterval(queryState, {
        active: waitMs !== false,
        baseMs: waitMs || MIN_FALLBACK_POLL_MS,
      });
    },
  });
}

/**
 * Whether a call has workers to show: false when it has no record (no Participants tab), undefined while unread.
 * A record still being collected and a failed read both show the tab, so the panel can say which.
 */
export function useHasWorkers(callExecutionId, callStatus = null) {
  const { data, isError } = useCallWorkers(callExecutionId, callStatus);
  if (isError) return true;
  return data === undefined ? undefined : data !== null;
}

export function useCallTraces(executionId, callExecutionId) {
  const queryClient = useQueryClient();
  const pollKey = `${executionId ?? ""}:${callExecutionId ?? ""}`;
  const suppressRetryForRef = useRef(null);
  const query = useQuery({
    queryKey: ["simulation-call-traces-v3", executionId, callExecutionId],
    queryFn: async ({ signal }) => {
      const response = await axios.get(
        endpoints.runResultsV3.traces(executionId),
        { params: { call_execution_id: callExecutionId }, signal },
      );
      return response.data;
    },
    enabled: !!executionId && !!callExecutionId,
    // Keep the client's default retry on initial load and manual retries,
    // but turn retries off on automatic missing-root polls.
    retry: (failureCount, error) => {
      if (suppressRetryForRef.current === pollKey) return false;
      const defaultRetry = queryClient.getDefaultOptions().queries?.retry;
      if (typeof defaultRetry === "function") {
        return defaultRetry(failureCount, error);
      }
      if (typeof defaultRetry === "number") {
        return failureCount < defaultRetry;
      }
      if (typeof defaultRetry === "boolean") {
        return defaultRetry;
      }
      return failureCount < 3;
    },
    // Handled inline by the Traces panel (which renders an error state with Retry)
    // so failed reads do not also pop a duplicate global error toast.
    meta: { errorHandled: true },
  });
  const { refetch } = query;
  const pollRefetch = useCallback(async () => {
    suppressRetryForRef.current = pollKey;
    try {
      return await refetch();
    } finally {
      if (suppressRetryForRef.current === pollKey) {
        suppressRetryForRef.current = null;
      }
    }
  }, [refetch, pollKey]);
  const traces = useMemo(
    () => (query.data?.traces ?? []).map(traceRow),
    [query.data],
  );
  return {
    projectId: query.data?.project_id ?? null,
    traces,
    isError: query.isError,
    // Pending until the first result settles (including offline/paused first reads where isFetching is false).
    isLoading: !!executionId && !!callExecutionId && query.isPending,
    isFetching: query.isFetching,
    // Reads this call's traces again, under the same key.
    refetch,
    pollRefetch,
  };
}

/**
 * The chat call drawer data source. Adapts the v3 response to the CallDetail
 * view-model while sharing its query cache with the voice drawer.
 * @param {?string} callExecId
 * @returns {{ callDetail: ?CallDetail, isLoading: boolean }}
 */
export function useCallDetail(callExecId) {
  const query = useCallExecutionV3Detail(callExecId);
  const callDetail = useMemo(() => mapCallDetail(query.data), [query.data]);
  return {
    callDetail,
    isLoading: !!callExecId && query.isPending,
    error: query.error,
  };
}
