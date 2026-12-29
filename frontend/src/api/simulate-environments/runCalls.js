import { useEffect, useMemo } from "react";
import {
  keepPreviousData,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { normalizeEvalResult } from "src/utils/evalResult";
import {
  SUB_GOAL_SUBJECT_KIND,
  SUB_GOAL_VERDICT,
  findMatchingSubGoal,
  resolveSubGoalVerdict,
  subGoalKey,
} from "src/api/simulate-environments/subGoals";
import { TRACE_COLUMNS } from "src/api/simulate-environments/traceColumns";
import { ACTIVE_EXECUTION_STATUSES } from "src/api/simulate-environments/runLifecycle";
import { formatTrialAttemptLabel } from "./liveRun.constants";
import {
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

/** Adapt the v3 run-results contract for the trace table. */

const to01 = (n) => (n == null ? null : n <= 1 ? n : n / 100);

export const DEFAULT_EVAL_PASS_THRESHOLD = 0.5;

function validThreshold(value) {
  if (typeof value === "boolean" || value == null || value === "") {
    return null;
  }
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed < 0 || parsed > 1) return null;
  return parsed;
}

/**
 * Reads an evaluation's configured pass threshold (0-1) from the first source
 * that carries one, returning null when unset or invalid.
 */
export function readEvalThreshold(...sources) {
  for (const source of sources) {
    if (!source || typeof source !== "object") continue;
    const candidates = [
      source.pass_threshold,
      source.passThreshold,
      source.threshold,
      source.config?.run_config?.pass_threshold,
      source.config?.pass_threshold,
      source.eval_config?.run_config?.pass_threshold,
      source.eval_config?.pass_threshold,
      source.eval_config?.threshold,
    ];
    for (const candidate of candidates) {
      const parsed = validThreshold(candidate);
      if (parsed !== null) return parsed;
    }
  }
  return null;
}

/**
 * Resolves an evaluation's pass threshold (0-1), falling back to 0.5 only when
 * no configured threshold is present on any source.
 */
export function resolveEvalThreshold(...sources) {
  return readEvalThreshold(...sources) ?? DEFAULT_EVAL_PASS_THRESHOLD;
}

function matchingSubGoal(row, name, data, col) {
  return findMatchingSubGoal(row?.sub_goal_results, [name], {
    subjectKind:
      data?.subject_kind ??
      data?.subjectKind ??
      col?.subject_kind ??
      col?.subjectKind ??
      SUB_GOAL_SUBJECT_KIND.TASK,
    subject: data?.subject ?? col?.subject ?? null,
    workerId:
      data?.worker_id ??
      data?.workerId ??
      col?.worker_id ??
      col?.workerId ??
      null,
  });
}

// One cell from a live `evaluations[]` entry — the array shape the isolated
// v3 run-results contract sends, where the server has already scored the eval.
function liveEvalCell(col, data, row) {
  const configuredThreshold = readEvalThreshold(
    data,
    col,
    row?.eval_metrics?.[col.id],
  );
  const threshold = configuredThreshold ?? DEFAULT_EVAL_PASS_THRESHOLD;
  const stored =
    data.value && typeof data.value === "object"
      ? storedEvalCell(col, data)
      : null;
  const name = data.name || col.name || col.column_name || col.id;
  const kind = col.kind ?? "evaluation";
  const subjectKind =
    data.subject_kind ??
    data.subjectKind ??
    col.subject_kind ??
    col.subjectKind ??
    SUB_GOAL_SUBJECT_KIND.TASK;
  const subject = data.subject ?? col.subject ?? null;
  const workerId =
    data.worker_id ?? data.workerId ?? col.worker_id ?? col.workerId ?? null;
  const matchedGoal =
    kind === "sub_goal" ? matchingSubGoal(row, name, data, col) : null;
  return {
    id: col.id,
    kind,
    name,
    subjectKind,
    ...(subject ? { subject } : {}),
    ...(workerId ? { workerId } : {}),
    score: data.score ?? stored?.score ?? to01(data.value?.score) ?? null,
    passed: data.passed ?? stored?.passed ?? null,
    label: typeof data.value === "string" ? data.value : stored?.label ?? null,
    reason: data.reason || matchedGoal?.reason || "",
    // "pending", "succeeded", "failed", "timed_out" or "skipped" — lets an
    // unscored cell say why.
    status: String(data.status || "succeeded").toLowerCase(),
    threshold,
    ...(configuredThreshold != null
      ? { passThreshold: configuredThreshold }
      : {}),
    removed: data.removed === true,
    required: data.required === true,
    // On a scenario row: how many trials passed, failed and were scored.
    trials: data.trials ?? null,
    ...(matchedGoal
      ? {
          verdict: matchedGoal.verdict ?? null,
          unscoredResult: matchedGoal.result ?? null,
          evidence: matchedGoal.evidence ?? null,
          citedTurn: matchedGoal.cited_turn ?? null,
        }
      : {}),
  };
}

// One cell from an `eval_metrics[evalId]` entry, normalised through the
// product's `normalizeEvalResult` — the eval-picker path, which also carries a
// since-removed eval's stored verdict marked `removed: true` so the chat call
// drawer's list-derived fallback (while `useCallDetail` is loading or errored)
// can mark it too — same expression as `runDetail.js`'s `callEvalResult`.
function storedEvalCell(col, data) {
  const configuredThreshold = readEvalThreshold(data, col);
  const threshold = configuredThreshold ?? DEFAULT_EVAL_PASS_THRESHOLD;
  const norm = normalizeEvalResult(
    data.value,
    data.type ?? col.eval_config?.output,
  );
  if (norm.kind === "empty") return null;
  let score = null;
  let passed = null;
  let label = null;
  if (norm.kind === "score") {
    score = to01(norm.score);
    passed = score != null ? score >= threshold : null;
  } else if (norm.kind === "passfail") {
    passed = norm.pass;
    score = passed == null ? null : passed ? 1 : 0;
    label = norm.label ?? null;
  } else if (norm.kind === "choices") {
    score = to01(norm.score);
    label = (norm.items || []).join(", ") || null;
  }
  return {
    id: col.id,
    kind: col.kind ?? "evaluation",
    name: data.name || col.column_name || col.name || col.id,
    score,
    passed,
    label,
    reason: data.reason || "",
    threshold,
    ...(configuredThreshold != null
      ? { passThreshold: configuredThreshold }
      : {}),
    ...(typeof data.required === "boolean" ? { required: data.required } : {}),
    removed: data.removed === true,
  };
}

// The server owns status, filtering, grouping, and evaluation normalization.
// A live verdict (the `evaluations[]` array) beats a stored one; a since-removed
// eval only survives in `eval_metrics`, keyed by config id, so fall to it there.
function evalResultFor(row, col) {
  const live = row?.evaluations?.find((item) => item.id === col.id);
  if (live) return liveEvalCell(col, live, row);
  const stored = row?.eval_metrics?.[col.id];
  if (stored) return storedEvalCell(col, stored);
  return null;
}

/**
 * Maps one raw call row → a `RunTask`. Pure.
 * @param {Object} row          A `results[]` row from `testExecutions.list`.
 * @param {Array} evalColumns   The `column_order` entries of type "evaluation".
 * @returns {import("./runDetail").RunTask}
 */
export function mapCallRow(
  row,
  evalColumns = [],
  { liveViewEnabled = false } = {},
) {
  const evalResults = evalColumns
    .map((col) => evalResultFor(row, col))
    .filter(Boolean);

  const outcome = row?.outcome;
  const status =
    outcome === "inconclusive" || outcome == null ? "unmeasured" : outcome;

  const trialIndex = row?.trial_index ?? null;
  const rawAttemptNumber = row?.attempt_number;
  const attemptNumber =
    typeof rawAttemptNumber === "number" &&
    Number.isInteger(rawAttemptNumber) &&
    rawAttemptNumber >= 1
      ? rawAttemptNumber
      : null;
  const scenarioName = liveViewEnabled
    ? row?.scenario ||
      row?.source_scenario_key ||
      row?.customer_name ||
      "Untitled scenario"
    : row?.source_scenario_key ||
      row?.scenario ||
      row?.customer_name ||
      "Untitled scenario";
  const trialAttemptLabel = liveViewEnabled
    ? formatTrialAttemptLabel(trialIndex, attemptNumber)
    : trialIndex
      ? `Trial ${trialIndex}`
      : null;
  return {
    id: row?.id,
    goal: row?.goal || row?.scenario || "Untitled goal",
    subGoalResults: row?.sub_goal_results ?? [],
    // The receipt's typed failure: which side broke (agent, grading, infrastructure, ...) and how.
    failureDomain: row?.failure_domain ?? null,
    failureCode: row?.failure_code ?? null,
    // A scenario row (`rows=scenarios`) stands for every trial, so keep its
    // name plain; show `Trial N` / `attempt M` only on call or trial rows.
    scenario:
      trialAttemptLabel && !row?.scenario_result
        ? `${scenarioName} · ${trialAttemptLabel}`
        : scenarioName,
    sourceScenario: scenarioName,
    // The key a re-run sends; null on calls the harness never tagged.
    sourceScenarioKey: row?.source_scenario_key ?? null,
    harnessOutcomeStatus: row?.harness_outcome_status ?? outcome ?? null,
    outcomeReason: row?.outcome_reason ?? null,
    requiredEvalsFailed: row?.required_evals_failed ?? [],
    trialIndex,
    attemptNumber,
    // On a scenario row: the result across its trials, how many passed and
    // ran, each trial in order, and why it failed. Null on a call row.
    scenarioResult: row?.scenario_result ?? null,
    trialsPassed: row?.trials_passed ?? null,
    trialsRun: row?.trials_run ?? null,
    trials: (row?.trials ?? []).map((trial) => ({
      trialIndex: trial.trial_index,
      callId: trial.call_id,
      outcome: trial.outcome,
      subGoalResults: trial.sub_goal_results ?? [],
    })),
    cause: row?.cause ?? null,
    scenarioDetails: row?.scenario_details ?? null,
    idealOutcome: row?.ideal_outcome ?? null,
    conversationBranch: row?.conversation_branch ?? null,
    persona: row?.persona || row?.customer_name || null,
    personaAttribution:
      row?.persona_attribution ?? row?.call_metadata?.persona_attribution ?? null,
    personaDetails: row?.persona_details ?? {
      name: row?.persona || row?.customer_name || null,
      voice: null,
      age: null,
      traits: [],
    },
    status,
    executionStatus: row?.execution_status ?? row?.status ?? null,
    critical: false,
    csat: row?.csat != null ? Math.round(row.csat * 10) / 10 : null,
    // How far the call's scoring got: `pending`, `succeeded`, `failed`,
    // `timed_out` or `not_applicable`; CSAT adds `skipped`. Null from an API
    // that predates scoring status.
    scoringStatus: row?.scoring_status ?? null,
    csatStatus: row?.csat_status ?? null,
    csatReason: row?.csat_reason ?? null,
    turns: row?.turn_count ?? null,
    latencyMs: row?.latency_ms ?? row?.avg_agent_latency ?? null,
    stopLatencyMs: row?.avg_stop_time_after_interruption ?? null,
    aiInterruptions: row?.ai_interruption_count ?? null,
    tokens: row?.tokens ?? row?.total_tokens ?? null,
    durationMs:
      row?.duration_seconds != null
        ? Math.round(row.duration_seconds * 1000)
        : row?.duration != null
          ? Math.round(row.duration * 1000)
          : null,
    // Background noise configuration used on a voice call (null on text or unset calls).
    backgroundNoise: row?.background_noise ?? null,
    backgroundNoiseLabel: row?.background_noise_label ?? null,
    backgroundNoiseOn:
      typeof row?.background_noise_on === "boolean"
        ? row.background_noise_on
        : null,
    // Routing hints for the call drawer.
    simulationCallType: row?.modality ?? row?.simulation_call_type ?? null,
    provider: row?.provider ?? null,
    evalResults,
  };
}

/**
 * Maps a v3 call-detail payload → the same `RunTask` a table row gives, for a
 * call opened without its list row (a `?rowId=` link to a row off the table's
 * page). The detail carries the row fields `build_call_rows` produces; the
 * rest fall back to the detail serializer's names. Pure.
 * @param {?Object} detail  A `GET /simulate/v3/call-executions/{id}/` payload.
 * @returns {?import("./runDetail").RunTask}
 */
export function taskFromCallDetail(detail, options) {
  if (!detail) return null;
  const columns = new Map();
  (detail.evaluations ?? []).forEach((evaluation) =>
    columns.set(evaluation.id, {
      id: evaluation.id,
      name: evaluation.name,
      ...(evaluation.subject_kind
        ? { subject_kind: evaluation.subject_kind }
        : {}),
      ...(evaluation.subject ? { subject: evaluation.subject } : {}),
      ...(evaluation.worker_id ? { worker_id: evaluation.worker_id } : {}),
    }),
  );
  Object.keys(detail.eval_metrics ?? {}).forEach((id) => {
    if (!columns.has(id)) columns.set(id, { id });
  });
  return mapCallRow(
    {
      ...detail,
      latency_ms: detail.avg_agent_latency ?? detail.avg_latency_ms ?? null,
      csat: detail.overall_score ?? null,
    },
    [...columns.values()],
    options,
  );
}

/**
 * Builds the `TraceColumn[]` descriptor list from the payload's `column_order`.
 * The fixed system columns come from the picker vocabulary; one column is
 * appended per real evaluation column (keyed by the eval id so it matches
 * `RunTask.evalResults[].id`). Ideal-outcome / conversation-branch columns from
 * the designer are dropped — the executions payload carries no per-call field
 * for them. Pure.
 * @param {Array} columnOrder
 * @returns {import("./runDetail").TraceColumn[]}
 */
export function buildTraceColumns(columnOrder = []) {
  const staticCols = TRACE_COLUMNS.filter((c) => c.key !== "subGoalEvals").map(
    (c) => ({
      key: c.key,
      label: c.label,
      defaultOn: c.defaultOn,
      width: c.width,
      group: c.group,
    }),
  );
  const evalCols = (columnOrder || []).map((c) => ({
    key: c.id,
    label: c.name || c.id,
    defaultOn: true,
    width: 150,
    group: c.kind === "sub_goal" ? "Sub-goal Results" : "Evaluations",
    ...(c.subject_kind ? { subjectKind: c.subject_kind } : {}),
    ...(c.subject ? { subject: c.subject } : {}),
    ...(c.worker_id ? { workerId: c.worker_id } : {}),
  }));
  return [...staticCols, ...evalCols];
}

/**
 * One `/calls/` `groups[]` entry's figures, as the group header reads them:
 * the call count, measured and passed calls, and the per-column aggregates.
 * The caller adds the group's rows. Pure.
 * @param {Object} group
 */
export function mapGroupAggregates(group) {
  const aggregates = group?.aggregates ?? {};
  const evals = Object.fromEntries(
    Object.entries(aggregates.evaluations ?? {}).map(([id, aggregate]) => [
      id,
      { scored: aggregate.scored, scoreSum: aggregate.score_sum },
    ]),
  );
  return {
    label: group?.label,
    count: group?.total,
    measured: group?.measured,
    passed: group?.outcomes?.passed ?? 0,
    passRate: group?.pass_rate ?? null,
    // The group's scenarios by result, over the whole group; null from a
    // server that only counts calls.
    scenarioOutcomes: group?.scenario_outcomes ?? null,
    agg: {
      csat: aggregates.csat ?? null,
      turns: aggregates.turns ?? null,
      latency: aggregates.latency_ms ?? null,
      stopLatency: aggregates.avg_stop_time_after_interruption ?? null,
      aiInterruptions: aggregates.ai_interruptions ?? null,
      tokens: aggregates.tokens ?? null,
      evals,
    },
  };
}

/**
 * The run header's read. Every calls page carries the same whole-run
 * `execution`, so a table whose counts are the whole run's feeds it, and the
 * header only fetches without one.
 * @param {string} executionId
 */
export const runSummaryKey = (executionId) => [
  "simulation-run-results-v3",
  executionId,
  "summary",
];

/**
 * The table's filters as the server reads them: the scenario chips' key is
 * `result` there. Pure.
 * @param {Object} [filters]
 */
export function serverCallFilters(filters = {}) {
  const { scenario_result: result, ...rest } = filters;
  return result?.length ? { ...rest, result } : rest;
}

/**
 * Whether a calls-list query's counts, its scoring counts included, are the
 * whole run's: no search, and no filter but the scenario chips, which the
 * server applies to scenario rows after it counts the calls. No query (no
 * table yet) narrows nothing. Pure.
 * @param {?{ search?: string, filters?: Object }} query
 */
export function countsWholeRun(query) {
  const { result: _result, ...narrowing } = serverCallFilters(
    query?.filters ?? {},
  );
  return !query?.search && !Object.keys(narrowing).length;
}

// The fields a scenario row reads over all of its trials.
function scenarioScores(scenario, trials, calls) {
  const trialRows = trials
    .map((trial) => calls.get(trial.call_execution_id))
    .filter(Boolean);
  const causeTrial =
    trials.find((trial) => trial.outcome === "failed") ??
    trials.find((trial) => trial.outcome !== "passed");
  return {
    // Null from a server that predates scenario scores: no trial's stands in.
    csat: scenario.csat ?? null,
    csat_status: scenario.csat_status ?? null,
    csat_reason: null,
    csat_scored: scenario.csat_scored ?? null,
    evaluations: (scenario.evaluations ?? []).map(scenarioEvaluation),
    eval_metrics: {},
    scoring_status: trialRows.some((row) => row.scoring_status === "pending")
      ? "pending"
      : trialRows[0]?.scoring_status ?? null,
    required_evals_failed: [
      ...new Set(trialRows.flatMap((row) => row.required_evals_failed ?? [])),
    ],
    sub_goal_results: scenarioSubGoals(trialRows),
    failure_domain: causeTrial
      ? calls.get(causeTrial.call_execution_id)?.failure_domain ?? null
      : null,
  };
}

// A choice tally as a cell label: the one choice, or each with its trials.
function choiceLabel(values) {
  const entries = Object.entries(values ?? {}).sort(([, a], [, b]) => b - a);
  if (!entries.length) return null;
  if (entries.length === 1) return entries[0][0];
  return entries.map(([choice, n]) => `${choice} (${n})`).join(", ");
}

/**
 * A scenario's eval, over its trials, as a live `evaluations[]` entry: failed
 * when any scored trial failed it, passed when every judged one passed, no
 * verdict for an eval without pass or fail. Pure.
 * @param {Object} evaluation  A `scenarios[].evaluations[]` entry.
 */
export function scenarioEvaluation(evaluation) {
  const judged = (evaluation.passed ?? 0) + (evaluation.failed ?? 0);
  const configuredThreshold = readEvalThreshold(evaluation);
  return {
    id: evaluation.id,
    name: evaluation.name,
    type: evaluation.type,
    required: evaluation.required,
    status: evaluation.status,
    score: evaluation.score_mean ?? null,
    passed: judged ? evaluation.failed === 0 : null,
    value: choiceLabel(evaluation.values),
    reason: evaluation.reason || "",
    ...(configuredThreshold != null
      ? { pass_threshold: configuredThreshold }
      : {}),
    ...(evaluation.subject_kind
      ? { subject_kind: evaluation.subject_kind }
      : {}),
    ...(evaluation.subject ? { subject: evaluation.subject } : {}),
    ...(evaluation.worker_id ? { worker_id: evaluation.worker_id } : {}),
    trials: {
      passed: evaluation.passed ?? 0,
      failed: evaluation.failed ?? 0,
      scored: evaluation.scored ?? 0,
      total: evaluation.total ?? 0,
    },
  };
}

// Each sub-goal over the trials: failed if any trial failed it, passed if all
// that judged it passed. With more than one trial, each also carries `trials`:
// how many met it, failed it and ran it, and which trials failed it.
export function scenarioSubGoals(trialRows) {
  const byGoal = new Map();
  const tally = new Map();
  trialRows.forEach((row, position) =>
    (row.sub_goal_results ?? []).forEach((goal) => {
      const key = subGoalKey(goal);
      const count = tally.get(key) ?? {
        met: 0,
        failed: 0,
        total: 0,
        failedIn: [],
      };
      const verdict = resolveSubGoalVerdict({
        verdict: goal.verdict,
        passed: goal.passed,
      });
      count.total += 1;
      if (verdict === SUB_GOAL_VERDICT.PASSED) count.met += 1;
      if (verdict === SUB_GOAL_VERDICT.FAILED) {
        count.failed += 1;
        count.failedIn.push(row.trial_index ?? position + 1);
      }
      tally.set(key, count);
      const seen = byGoal.get(key);
      if (!seen) {
        byGoal.set(key, { ...goal });
      } else if (goal.passed === false) {
        if (seen.passed !== false || (!seen.reason && goal.reason)) {
          byGoal.set(key, { ...goal, passed: false });
        }
      } else if (goal.passed === true) {
        if (
          seen.passed == null ||
          (seen.passed === true && !seen.reason && goal.reason)
        ) {
          byGoal.set(key, { ...goal, passed: true });
        }
      } else if (seen.passed == null && !seen.reason && goal.reason) {
        byGoal.set(key, { ...goal });
      }
    }),
  );
  if (trialRows.length < 2) return [...byGoal.values()];
  return [...byGoal.entries()].map(([key, goal]) => ({
    ...goal,
    trials: tally.get(key),
  }));
}

/**
 * A `rows=scenarios` response in the shape the table reads: `results` holds
 * one row per scenario (its first trial's call, id included) with the
 * scenario's fields, groups list those rows, and the chips read the counts.
 * A scenario row's CSAT, evals, sub-goals and scoring read all of its trials,
 * never only the first. Any other response passes through. Pure.
 * @param {Object} data
 */
export function toScenarioRows(data) {
  if (data?.rows !== "scenarios") return data;
  const calls = new Map((data.results ?? []).map((row) => [row.id, row]));
  const idByKey = new Map();
  const results = (data.scenarios ?? []).map((scenario) => {
    const trials = scenario.trials ?? [];
    const firstId = trials[0]?.call_execution_id;
    idByKey.set(scenario.scenario_key, firstId);
    // The scenario's own figures win over its first trial's where it has one.
    const figures = Object.entries(scenario.metrics ?? {})
      .filter(([, value]) => value != null)
      // The figures are trial averages; a token count reads as a whole number.
      .map(([key, value]) => [
        key,
        key === "tokens" ? Math.round(value) : value,
      ]);
    return {
      ...(calls.get(firstId) ?? {}),
      ...Object.fromEntries(figures),
      id: firstId,
      trial_index: null,
      attempt_number: null,
      scenario_result: scenario.result,
      trials_passed: scenario.trials_passed,
      trials_run: scenario.trials_total,
      trials: trials.map((trial) => ({
        trial_index: trial.trial_index,
        call_id: trial.call_execution_id,
        outcome: trial.outcome,
        // The trial's own sub-goals, for the row's trial chips.
        sub_goal_results:
          calls.get(trial.call_execution_id)?.sub_goal_results ?? [],
      })),
      cause: scenario.cause ?? null,
      ...scenarioScores(scenario, trials, calls),
    };
  });
  return {
    ...data,
    results,
    groups: (data.groups ?? []).map((group) => ({
      ...group,
      result_ids: group.scenario_keys
        ? group.scenario_keys.map((key) => idByKey.get(key)).filter(Boolean)
        : group.result_ids,
      // The header counts the group's rows, under every filter.
      scenario_outcomes:
        group.matched_result_counts ?? group.result_counts ?? null,
    })),
    scenario_status_counts: data.result_counts ?? null,
  };
}

/**
 * One calls-list request, stamped with when it was sent. Writes to the header
 * entry are ordered by that stamp, so an older snapshot never replaces a newer
 * one however the responses arrive.
 * @param {string} executionId
 * @param {Object} params
 * @param {{ signal?: AbortSignal }} [options]
 */
export function fetchRunCalls(executionId, params, { signal } = {}) {
  const requestedAt = Date.now();
  return axios
    .get(endpoints.runResultsV3.calls(executionId), { params, signal })
    .then((response) => ({ ...toScenarioRows(response.data), requestedAt }));
}

/**
 * The calls-list request for one page, as react-query options. The table hook
 * and the call drawer's page-crossing fetch both build it here, so they always
 * share one cache entry per page.
 * @param {string} executionId
 * @param {{ page?: number, limit?: number, search?: string, filters?: Object, groupBy?: string, unit?: "scenario" }} [opts]
 *   `unit: "scenario"` asks for one row per scenario with its trials nested
 *   (`rows=scenarios`).
 */
export function runCallsQueryOptions(executionId, opts = {}) {
  const {
    page = 1,
    limit = 100,
    search = "",
    filters = {},
    groupBy = "goal",
    unit = null,
  } = opts;
  return {
    queryKey: [
      "simulation-run-results-v3",
      executionId,
      page,
      limit,
      search,
      filters,
      groupBy,
      // Only when asked, so a call-row key stays what it was.
      ...(unit ? [unit] : []),
    ],
    queryFn: ({ signal } = {}) =>
      fetchRunCalls(
        executionId,
        {
          page,
          page_size: limit,
          search,
          filters: JSON.stringify(serverCallFilters(filters)),
          ...(groupBy ? { group_by: groupBy } : {}),
          ...(unit === "scenario" ? { rows: "scenarios" } : {}),
        },
        { signal },
      ),
    staleTime: 1000 * 60,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
  };
}

/**
 * A run waiting for sandbox capacity moves up the queue when a run ahead of it
 * leaves, and that push carries the other run's ids, never this one's. So while
 * a cached snapshot of this run says it is waiting, any hosted job update may
 * have moved it, and a mount reads it again instead of showing an old position.
 */
export function isWaitingForCapacity(snapshot) {
  return snapshot?.execution?.capacity_queue?.state === "waiting_for_capacity";
}

/** Whether any cached read of this run says it is waiting for capacity. */
export function cachedRunWaitsForCapacity(queryClient, executionId) {
  return queryClient
    .getQueriesData({ queryKey: ["simulation-run-results-v3", executionId] })
    .some(([, snapshot]) => isWaitingForCapacity(snapshot));
}

/** The push events that can change a run: its own, or any job's while it waits for capacity. */
export function runUpdateMatches(event, queryClient, executionId) {
  if (
    event.resource !== ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
    event.resource !== ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB
  ) {
    return false;
  }
  if (event.test_execution_id === String(executionId)) return true;
  return (
    event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
    cachedRunWaitsForCapacity(queryClient, executionId)
  );
}

/** Read a waiting run again on every mount: its queue position may have moved while it was off screen. */
export const refetchWaitingRunOnMount = (q) =>
  isWaitingForCapacity(q.state.data) ? "always" : true;

export const LARGE_RUN_POLL_CALL_THRESHOLD = 200;
export const LARGE_RUN_FALLBACK_POLL_MS = 12_000;

function isActiveOrScoring(snapshot) {
  return (
    ACTIVE_EXECUTION_STATUSES.has(snapshot?.execution?.status) ||
    snapshot?.summary?.scoring?.pending > 0
  );
}

/**
 * Larger active runs rescan more rows per poll, so back off their base polling
 * cadence above LARGE_RUN_POLL_CALL_THRESHOLD while keeping smaller runs fast.
 */
export function runCallsPollBaseMs(snapshot, header) {
  const total = Math.max(
    Number(snapshot?.summary?.total ?? 0),
    Number(header?.summary?.total ?? 0),
    Number(snapshot?.count ?? 0),
  );
  return total >= LARGE_RUN_POLL_CALL_THRESHOLD
    ? LARGE_RUN_FALLBACK_POLL_MS
    : MIN_FALLBACK_POLL_MS;
}

/**
 * The per-call table hook. Reads the product's real executions list and adapts
 * it to `{ tasks, columns, count }`. `opts` mirror the product grid's params.
 * @param {string} executionId
 * @param {{ page?: number, limit?: number, search?: string, filters?: Object, groupBy?: string, enabled?: boolean }} [opts]
 * @returns {{ tasks: import("./runDetail").RunTask[],
 *   columns: import("./runDetail").TraceColumn[], count: number,
 *   isLoading: boolean, isFirstLoad: boolean }}
 */
export function useRunCalls(executionId, opts = {}) {
  // `keepPrevious` keeps the last page's facets and columns visible while the next loads.
  const {
    enabled = true,
    keepPrevious = false,
    liveViewEnabled = false,
    ...listOpts
  } = opts;
  const queryClient = useQueryClient();
  const wholeRun = countsWholeRun(listOpts);
  const queryOptions = runCallsQueryOptions(executionId, listOpts);
  const isEnabled = !!executionId && enabled;
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) => runUpdateMatches(event, queryClient, executionId),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: ["simulation-run-results-v3", executionId],
      });
    },
  });
  const query = useQuery({
    ...queryOptions,
    ...(keepPrevious ? { placeholderData: keepPreviousData } : {}),
    enabled: isEnabled,
    refetchOnMount: refetchWaitingRunOnMount,
    // A finished run can still have calls scoring (an eval added later, a
    // failed run's late verdicts), so keep polling until none are pending.
    // Clearing filters can restore a page older than the active run header.
    refetchInterval: (q) => {
      const page = q.state.data;
      const header = wholeRun
        ? queryClient.getQueryData(runSummaryKey(executionId))
        : undefined;
      return fallbackRefetchInterval(q, {
        active:
          isActiveOrScoring(page) ||
          (header?.requestedAt != null &&
            page?.requestedAt != null &&
            header.requestedAt > page.requestedAt &&
            isActiveOrScoring(header)),
        baseMs: runCallsPollBaseMs(page, header),
      });
    },
  });

  const data = query.data;
  const { dataUpdatedAt, isPlaceholderData } = query;
  useEffect(() => {
    // A page kept on screen while the next loads answers the query before
    // this one, whose counts may not be the whole run's.
    if (isPlaceholderData || !data?.execution || data.requestedAt == null)
      return;
    const key = runSummaryKey(executionId);
    const header = queryClient.getQueryData(key);
    // Only a snapshot requested later than the header's replaces it.
    if (header?.requestedAt != null && header.requestedAt >= data.requestedAt) {
      // Clearing a filter within staleTime can restore an older cached
      // unfiltered page that says completed while the header knows the run is
      // still active or scoring; refetch that page so the header can settle.
      if (
        wholeRun &&
        header.requestedAt > data.requestedAt &&
        isActiveOrScoring(header) &&
        !isActiveOrScoring(data)
      ) {
        queryClient.invalidateQueries({ queryKey: queryOptions.queryKey });
      }
      return;
    }
    if (!wholeRun) {
      // A search or filter counts only the calls it matches, so the header
      // reads the run itself. It reads again when this page saw what it
      // hasn't: the run in another state, or calls still scoring. Also
      // invalidate any active whole-run table query in case the table owns the
      // header cache (making the header's own query disabled).
      if (
        header &&
        (data.execution.status !== header.execution?.status ||
          (data.summary?.scoring?.pending > 0 &&
            !(header.summary?.scoring?.pending > 0)))
      ) {
        queryClient.invalidateQueries({ queryKey: key });
        queryClient.invalidateQueries({
          queryKey: ["simulation-run-results-v3", executionId],
          predicate: (q) =>
            countsWholeRun({
              search: q.queryKey[4],
              filters: q.queryKey[5],
            }),
        });
      }
      return;
    }
    queryClient.setQueryData(
      key,
      {
        execution: data.execution,
        // The calls table owns this cache entry on the default tab. Preserve
        // the server's run-level scoring summary so the header can observe
        // pending verdicts and invalidate dependent data when they settle.
        summary: data.summary,
        requestedAt: data.requestedAt,
      },
      { updatedAt: dataUpdatedAt },
    );
  }, [
    data,
    dataUpdatedAt,
    executionId,
    isPlaceholderData,
    queryClient,
    queryOptions.queryKey,
    wholeRun,
  ]);
  const { tasks, columns, count, groups, facets, summary, totalPages } =
    useMemo(() => {
      if (!data) {
        return {
          tasks: [],
          columns: [],
          count: 0,
          groups: [],
          facets: {},
          summary: null,
          totalPages: 1,
        };
      }
      const evalColumns = data.evaluation_columns ?? [];
      const rows = (data.results ?? []).map((row) =>
        mapCallRow(row, evalColumns, { liveViewEnabled }),
      );
      const rowsById = new Map(rows.map((row) => [row.id, row]));
      // An actor group is named by the actor's key; the Actor filter's
      // facet carries its name, and "none" is a call with no actor.
      const actorNames = new Map([
        ["none", "Simulated user only"],
        ...(data.facets?.actor ?? []).map((one) => [one.value, one.label]),
      ]);
      const serverGroups = (data.groups ?? []).map((group) => ({
        ...mapGroupAggregates(group),
        ...(listOpts.groupBy === "actor" && actorNames.has(group.key)
          ? { label: actorNames.get(group.key) }
          : {}),
        rows: (group.result_ids ?? [])
          .map((id) => rowsById.get(id))
          .filter(Boolean),
      }));
      return {
        tasks: rows,
        columns: buildTraceColumns(evalColumns),
        count: data.count ?? rows.length,
        groups: serverGroups,
        facets: data.facets ?? {},
        summary: data.summary ?? null,
        totalPages: data.total_pages ?? 1,
      };
    }, [data, listOpts.groupBy, liveViewEnabled]);
  const statusCounts = useMemo(() => data?.status_counts ?? {}, [data]);
  // Scenarios by result for the chips; null while the server counts calls.
  const scenarioStatusCounts = data?.scenario_status_counts ?? null;
  const levelLabels = useMemo(() => data?.level_labels ?? {}, [data]);

  return {
    tasks,
    columns,
    count,
    groups,
    facets,
    levelLabels,
    statusCounts,
    scenarioStatusCounts,
    summary,
    totalPages,
    agentType: data?.execution?.agent_type ?? null,
    runActive: ACTIVE_EXECUTION_STATUSES.has(data?.execution?.status),
    isLoading: !!executionId && (query.isPending || query.isPlaceholderData),
    // No response yet and nothing kept over from an earlier one. Unlike
    // isLoading, a reload that shows the previous page's data is not this.
    isFirstLoad: !!executionId && query.isPending,
    error: query.error,
  };
}
