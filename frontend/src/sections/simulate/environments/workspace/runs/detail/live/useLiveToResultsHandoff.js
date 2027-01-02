import { useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
  isTerminalLiveRunStatus,
} from "src/api/simulate-environments/liveRun";
import { runCostKey } from "src/api/simulate-environments/runCost";
import {
  callDetailKeyPrefix,
  compareRunsKeyPrefix,
  runAnalyticsKey,
  runResultsKey,
} from "src/api/simulate-environments/runEvals";
import { kpisQueryOptions } from "src/hooks/useKpis";
import { stopChipOf } from "src/api/simulate-environments/runLifecycle";
import { RUN_STOP_KIND } from "./liveStop.constants";
import {
  LIVE_RUN_VIEW_MODE,
  TERMINAL_RUN_STATUS_META,
} from "./runCost.constants";

const EMPTY_LIST = Object.freeze([]);

export const RUN_TRIAL_SCOPE = Object.freeze({
  FINISHED: "finished",
});

// Strictly non-finished lifecycle states (never "error", since finished
// non-agent unscorable receipts carry state="done" with backend outcome="error").
const NON_FINISHED_CALL_STATUSES = new Set([
  LIVE_TRIAL_STATE.QUEUED,
  "in_progress",
  LIVE_TRIAL_STATE.RUNNING,
  LIVE_TRIAL_STATE.GRADING,
  LIVE_TRIAL_STATE.INTERRUPTED,
  LIVE_TRIAL_STATE.NOT_STARTED,
  "cancelled",
  "not_run",
]);

/**
 * Derives the canonical terminal run status chip key from `run.status` or `run.stop`.
 * @param {Object | null | undefined} run
 */
const ENDPOINT_STOP_STATUSES = new Set([
  LIVE_RUN_STATUS.STOP_REQUESTED,
  LIVE_RUN_STATUS.STOP_UNCONFIRMED,
  LIVE_RUN_STATUS.STOPPED,
  LIVE_RUN_STATUS.INTERRUPTED,
  "cancelling",
  "cancelled",
]);

const ACTIVE_NON_TERMINAL_STATUSES = new Set([
  LIVE_RUN_STATUS.QUEUED,
  LIVE_RUN_STATUS.RUNNING,
  LIVE_RUN_STATUS.STOP_REQUESTED,
]);

export function deriveTerminalRunStatus(run) {
  if (
    run?.stop?.kind === RUN_STOP_KIND.ENDPOINT &&
    (!run?.status || ENDPOINT_STOP_STATUSES.has(run.status))
  ) {
    return LIVE_RUN_STATUS.STOP_REQUESTED;
  }
  if (
    run?.status &&
    isTerminalLiveRunStatus(run.status) &&
    TERMINAL_RUN_STATUS_META[run.status]
  ) {
    return run.status;
  }
  if (ACTIVE_NON_TERMINAL_STATUSES.has(run?.status)) {
    return null;
  }
  const fromStop = stopChipOf(run?.stop);
  if (
    fromStop &&
    fromStop !== LIVE_RUN_STATUS.STOP_REQUESTED &&
    TERMINAL_RUN_STATUS_META[fromStop]
  ) {
    return fromStop;
  }
  return null;
}

/**
 * Invalidates all react-query caches powering the finished results view so
 * live -> results hand-off happens in place on the same URL (D9).
 */
export function invalidateRunResultsCaches(
  queryClient,
  executionId,
  { runTestId } = {},
) {
  if (!queryClient || !executionId) return;
  // runResultsKey is the shared prefix for both runSummaryKey and all useRunCalls pages.
  queryClient.invalidateQueries({ queryKey: runResultsKey(executionId) });
  queryClient.invalidateQueries({ queryKey: runAnalyticsKey(executionId) });
  queryClient.invalidateQueries({
    queryKey: kpisQueryOptions(executionId).queryKey,
  });
  queryClient.invalidateQueries({ queryKey: runCostKey(executionId) });
  queryClient.invalidateQueries({ queryKey: callDetailKeyPrefix });
  queryClient.invalidateQueries({ queryKey: compareRunsKeyPrefix });
  if (runTestId) {
    queryClient.invalidateQueries({
      queryKey: ["run-test-executions", runTestId],
    });
  }
}

/**
 * Separates finished trials from unfinished (interrupted / not_started) trials.
 * Unfinished trials keep verdict=null and are never counted as agent failures (T20).
 * @param {Array<Object>} trials
 */
export function partitionTerminalRunTrials(trials = EMPTY_LIST) {
  if (!Array.isArray(trials) || trials.length === 0) {
    return {
      finishedTrials: EMPTY_LIST,
      interruptedTrials: EMPTY_LIST,
      notStartedTrials: EMPTY_LIST,
      unfinishedTrials: EMPTY_LIST,
      activeTrials: EMPTY_LIST,
    };
  }

  const finishedTrials = [];
  const interruptedTrials = [];
  const notStartedTrials = [];
  const unfinishedTrials = [];
  const activeTrials = [];

  for (const trial of trials) {
    if (!trial || typeof trial !== "object") continue;
    if (trial.state === LIVE_TRIAL_STATE.DONE) {
      finishedTrials.push(trial);
    } else if (trial.state === LIVE_TRIAL_STATE.INTERRUPTED) {
      const normalized =
        trial.verdict === null ? trial : { ...trial, verdict: null };
      interruptedTrials.push(normalized);
      unfinishedTrials.push(normalized);
    } else if (trial.state === LIVE_TRIAL_STATE.NOT_STARTED) {
      const normalized =
        trial.verdict === null ? trial : { ...trial, verdict: null };
      notStartedTrials.push(normalized);
      unfinishedTrials.push(normalized);
    } else {
      activeTrials.push(trial);
    }
  }

  return {
    finishedTrials,
    interruptedTrials,
    notStartedTrials,
    unfinishedTrials,
    activeTrials,
  };
}

/**
 * Filters results-table call rows on a stopped/terminal run so only finished
 * trials appear as results while interrupted/not_started trials stay excluded (T20).
 * @param {Array<Object>} calls
 * @param {Array<Object>} trials
 */
export function filterStoppedRunResultCalls(
  calls = EMPTY_LIST,
  trials = EMPTY_LIST,
) {
  if (!Array.isArray(calls) || calls.length === 0) {
    return EMPTY_LIST;
  }

  const trialByCallId = new Map();
  const trialByScenarioKey = new Map();
  if (Array.isArray(trials)) {
    for (const trial of trials) {
      if (!trial || typeof trial !== "object") continue;
      if (trial.call_execution_id) {
        trialByCallId.set(trial.call_execution_id, trial);
      }
      if (trial.scenario_key) {
        trialByScenarioKey.set(trial.scenario_key, trial);
      }
    }
  }

  return calls.filter((call) => {
    if (!call || typeof call !== "object") return false;
    const callId = call.call_execution_id ?? call.id ?? null;
    const scenarioKey =
      call.scenario_key ?? call.execution_key ?? call.sourceScenarioKey ?? null;
    const matchedTrial =
      (callId ? trialByCallId.get(callId) : null) ??
      (scenarioKey ? trialByScenarioKey.get(scenarioKey) : null) ??
      null;

    if (matchedTrial) {
      return matchedTrial.state === LIVE_TRIAL_STATE.DONE;
    }

    const rowState = String(
      call.state ?? call.trial_state ?? call.status ?? "",
    ).toLowerCase();
    if (rowState && NON_FINISHED_CALL_STATUSES.has(rowState)) {
      return false;
    }
    return true;
  });
}

const NON_FINISHED_STATUS_COUNT_KEYS = new Set([
  LIVE_TRIAL_STATE.QUEUED,
  "in_progress",
  LIVE_TRIAL_STATE.RUNNING,
  LIVE_TRIAL_STATE.GRADING,
  LIVE_TRIAL_STATE.INTERRUPTED,
  LIVE_TRIAL_STATE.NOT_STARTED,
  "cancelled",
  "not_run",
]);

/**
 * Restricts server call-list filters to finished call_execution_ids when a
 * stopped/interrupted run has unfinished trials (T20).
 */
export function buildFinishedOnlyServerFilters(
  serverFilters = {},
  finishedCallExecutionIds = null,
) {
  const existingScope = Array.isArray(serverFilters.trial_scope)
    ? serverFilters.trial_scope
    : [];
  const nextFilters = {
    ...serverFilters,
    trial_scope: [...new Set([...existingScope, RUN_TRIAL_SCOPE.FINISHED])],
  };

  if (!Array.isArray(finishedCallExecutionIds)) {
    return {
      filters: nextFilters,
      empty: false,
      serverFinishedFiltered: true,
    };
  }
  if (finishedCallExecutionIds.length === 0) {
    return {
      filters: nextFilters,
      empty: true,
      serverFinishedFiltered: true,
    };
  }
  const finishedIdSet = new Set(finishedCallExecutionIds);
  const existingIds = Array.isArray(serverFilters.call_execution_id)
    ? serverFilters.call_execution_id
    : null;
  const scopedIds = existingIds
    ? existingIds.filter((id) => finishedIdSet.has(id))
    : finishedCallExecutionIds;
  if (scopedIds.length === 0) {
    return {
      filters: nextFilters,
      empty: true,
      serverFinishedFiltered: true,
    };
  }
  return {
    filters: {
      ...nextFilters,
      call_execution_id: scopedIds,
    },
    empty: false,
    serverFinishedFiltered: true,
  };
}

/**
 * Projects RunTraceTable data so stopped/interrupted runs display only finished
 * trials across flat rows, grouped rows, status filter chips, total count, and
 * pagination (T20).
 */
export function projectFinishedOnlyRunCalls({
  tasks = EMPTY_LIST,
  groups = EMPTY_LIST,
  count = 0,
  statusCounts = {},
  scenarioStatusCounts = null,
  totalPages = 1,
  pageSize = 50,
  trials = EMPTY_LIST,
  serverFinishedFiltered = false,
} = {}) {
  const safeTasks = Array.isArray(tasks) ? tasks : EMPTY_LIST;
  const finishedTasks = filterStoppedRunResultCalls(safeTasks, trials);
  const finishedTaskIds = new Set(
    finishedTasks
      .map((task) => task?.call_execution_id ?? task?.id)
      .filter(Boolean),
  );
  const droppedTasks = safeTasks.filter(
    (task) => !finishedTaskIds.has(task?.call_execution_id ?? task?.id),
  );
  const excludedFromPage = droppedTasks.length;

  const safeGroups = Array.isArray(groups) ? groups : EMPTY_LIST;
  const filteredGroups = safeGroups
    .map((group) => {
      const originalRows = Array.isArray(group?.rows) ? group.rows : EMPTY_LIST;
      const filteredRows = filterStoppedRunResultCalls(originalRows, trials);
      if (filteredRows.length === 0) return null;
      if (filteredRows.length === originalRows.length) {
        return group;
      }
      const passedCount = filteredRows.filter(
        (row) => row.status === LIVE_TRIAL_VERDICT.PASSED,
      ).length;
      const failedCount = filteredRows.filter(
        (row) => row.status === LIVE_TRIAL_VERDICT.FAILED,
      ).length;
      const measuredCount = passedCount + failedCount;
      return {
        ...group,
        rows: filteredRows,
        count: filteredRows.length,
        passed: passedCount,
        measured: measuredCount,
        passRate:
          measuredCount > 0
            ? Math.round((passedCount / measuredCount) * 100)
            : null,
      };
    })
    .filter(Boolean);

  const rawStatusCounts =
    statusCounts && typeof statusCounts === "object" ? statusCounts : {};
  const filteredStatusCounts = {};
  let nonFinishedBucketSum = 0;
  for (const [bucketKey, bucketValue] of Object.entries(rawStatusCounts)) {
    const numericCount = Number(bucketValue) || 0;
    if (NON_FINISHED_STATUS_COUNT_KEYS.has(bucketKey)) {
      nonFinishedBucketSum += numericCount;
    } else {
      filteredStatusCounts[bucketKey] = numericCount;
    }
  }

  let serverIgnoredFinishedFilter = false;
  for (const droppedTask of droppedTasks) {
    const droppedStatus = String(
      droppedTask?.status ?? droppedTask?.state ?? "",
    ).toLowerCase();
    if (NON_FINISHED_CALL_STATUSES.has(droppedStatus)) {
      serverIgnoredFinishedFilter = true;
    }
    if (!droppedStatus || NON_FINISHED_STATUS_COUNT_KEYS.has(droppedStatus)) {
      continue;
    }
    if (typeof filteredStatusCounts[droppedStatus] === "number") {
      filteredStatusCounts[droppedStatus] = Math.max(
        0,
        filteredStatusCounts[droppedStatus] - 1,
      );
    } else if (
      droppedStatus === LIVE_TRIAL_VERDICT.UNMEASURED &&
      typeof filteredStatusCounts.inconclusive === "number"
    ) {
      filteredStatusCounts.inconclusive = Math.max(
        0,
        filteredStatusCounts.inconclusive - 1,
      );
    }
  }

  let filteredScenarioStatusCounts = null;
  if (scenarioStatusCounts && typeof scenarioStatusCounts === "object") {
    filteredScenarioStatusCounts = {};
    for (const [bucketKey, bucketValue] of Object.entries(
      scenarioStatusCounts,
    )) {
      if (!NON_FINISHED_STATUS_COUNT_KEYS.has(bucketKey)) {
        filteredScenarioStatusCounts[bucketKey] = Number(bucketValue) || 0;
      }
    }
    for (const droppedTask of droppedTasks) {
      const droppedResult = String(
        droppedTask?.scenarioResult ?? droppedTask?.scenario_result ?? "",
      ).toLowerCase();
      if (
        !droppedResult ||
        NON_FINISHED_STATUS_COUNT_KEYS.has(droppedResult) ||
        typeof filteredScenarioStatusCounts[droppedResult] !== "number"
      ) {
        continue;
      }
      filteredScenarioStatusCounts[droppedResult] = Math.max(
        0,
        filteredScenarioStatusCounts[droppedResult] - 1,
      );
    }
  }

  const baseCount = Number(count) || 0;
  const baseTotalPages = Math.max(
    1,
    Number(totalPages) || Math.ceil(baseCount / Math.max(1, pageSize)),
  );
  let filteredCount = baseCount;
  let filteredTotalPages = baseTotalPages;

  if (!serverFinishedFiltered || excludedFromPage > 0) {
    const totalExcluded =
      !serverFinishedFiltered || serverIgnoredFinishedFilter
        ? Math.max(excludedFromPage, nonFinishedBucketSum)
        : excludedFromPage;
    filteredCount =
      finishedTasks.length === 0 && safeTasks.length > 0 && baseTotalPages <= 1
        ? 0
        : Math.max(finishedTasks.length, baseCount - totalExcluded);
    filteredTotalPages = Math.max(
      1,
      Math.ceil(filteredCount / Math.max(1, pageSize)),
    );
  }

  return {
    tasks: finishedTasks,
    groups: filteredGroups,
    count: filteredCount,
    statusCounts: filteredStatusCounts,
    scenarioStatusCounts: filteredScenarioStatusCounts,
    totalPages: filteredTotalPages,
  };
}

function applyScenarioPassRate(
  trialSummary,
  reliability,
  reliabilityPending = false,
) {
  const scenarioCounts =
    reliability?.scenario_result_counts &&
    typeof reliability.scenario_result_counts === "object"
      ? reliability.scenario_result_counts
      : null;
  if (!scenarioCounts) {
    if (reliabilityPending) {
      return {
        ...trialSummary,
        passRatePct: null,
        passRatePending: true,
      };
    }
    return trialSummary;
  }
  const scenarioScored = Number(scenarioCounts.scored) || 0;
  const scenarioPassRate = reliability.scenario_pass_rate;
  const hasScenarioPassRate =
    scenarioScored > 0 &&
    typeof scenarioPassRate === "number" &&
    Number.isFinite(scenarioPassRate);
  return {
    ...trialSummary,
    passRatePct: hasScenarioPassRate ? Math.round(scenarioPassRate) : null,
    scenarioCounts,
    passRateSource: "scenario",
  };
}

/**
 * Derives consistent results header counts and pass rate from run counts or trials.
 * When scenario-level reliability counts are available, uses `scenario_pass_rate`
 * so multi-trial runs match ReliabilityHeadline, the Runs list, and Compare.
 * While reliability is still pending, omits the pass rate rather than flashing
 * a trial-level percentage that would jump to the scenario rate on settle.
 * Unfinished and unmeasured trials never penalize the agent pass rate.
 * @param {Object | null | undefined} run
 * @param {Array<Object>} trials
 * @param {Object | null | undefined} [reliability]
 * @param {{ reliabilityPending?: boolean }} [options]
 */
export function deriveResultsSummary(
  run,
  trials = EMPTY_LIST,
  reliability = null,
  { reliabilityPending = false } = {},
) {
  const counts = run?.counts;
  if (counts && typeof counts === "object") {
    const passed = Number(counts.passed) || 0;
    const failed = Number(counts.failed) || 0;
    const notScored = Number(counts.not_scored) || 0;
    const interrupted = Number(counts.interrupted) || 0;
    const notStarted = Number(counts.not_started) || 0;
    const evaluated =
      typeof counts.done === "number"
        ? counts.done
        : passed + failed + notScored;
    const requested = Number(counts.total) || 0;
    const scored = passed + failed;
    const unfinished = interrupted + notStarted;
    return applyScenarioPassRate(
      {
        requested,
        evaluated,
        passed,
        failed,
        notScored,
        interrupted,
        notStarted,
        unfinished,
        scored,
        passRatePct: scored > 0 ? Math.round((passed / scored) * 100) : null,
        isPartial: requested > 0 && evaluated < requested,
      },
      reliability,
      reliabilityPending,
    );
  }

  const { finishedTrials, interruptedTrials, notStartedTrials } =
    partitionTerminalRunTrials(trials);

  let passed = 0;
  let failed = 0;
  let notScored = 0;
  for (const trial of finishedTrials) {
    if (trial.verdict === LIVE_TRIAL_VERDICT.PASSED) {
      passed += 1;
    } else if (trial.verdict === LIVE_TRIAL_VERDICT.FAILED) {
      failed += 1;
    } else {
      notScored += 1;
    }
  }

  const evaluated = finishedTrials.length;
  const interrupted = interruptedTrials.length;
  const notStarted = notStartedTrials.length;
  const unfinished = interrupted + notStarted;
  const requested = Array.isArray(trials) ? trials.length : 0;
  const scored = passed + failed;

  return applyScenarioPassRate(
    {
      requested,
      evaluated,
      passed,
      failed,
      notScored,
      interrupted,
      notStarted,
      unfinished,
      scored,
      passRatePct: scored > 0 ? Math.round((passed / scored) * 100) : null,
      isPartial: requested > 0 && evaluated < requested,
    },
    reliability,
    reliabilityPending,
  );
}

/**
 * Watches `run.status` transitioning to a terminal LiveRunStatus, invalidates
 * existing results/summary/calls/analytics/cost react-query caches in place
 * without navigating or reloading (D9), and partitions stopped-run trials so
 * only finished trials appear as results (T20).
 *
 * @param {{
 *   executionId?: string | null,
 *   run?: Object | null,
 *   trials?: Array<Object>,
 *   calls?: Array<Object> | null,
 *   onHandoff?: (payload: { executionId: string, previousStatus: string, status: string }) => void,
 * }} params
 */
export function useLiveToResultsHandoff({
  executionId,
  run,
  trials = EMPTY_LIST,
  calls = null,
  onHandoff,
} = {}) {
  const queryClient = useQueryClient();
  const status = run?.status ?? null;
  const runTestId = run?.run_test_id ?? null;
  const isTerminal = isTerminalLiveRunStatus(status);
  const viewMode = isTerminal
    ? LIVE_RUN_VIEW_MODE.RESULTS
    : LIVE_RUN_VIEW_MODE.LIVE;

  const [hasHandedOff, setHasHandedOff] = useState(false);
  const previousRef = useRef({ executionId: null, status: null });
  const onHandoffRef = useRef(onHandoff);
  onHandoffRef.current = onHandoff;

  useEffect(() => {
    const previous = previousRef.current;
    previousRef.current = { executionId: executionId ?? null, status };

    if (!executionId || !status) {
      if (previous.executionId !== (executionId ?? null)) {
        setHasHandedOff(false);
      }
      return;
    }

    if (previous.executionId !== executionId) {
      setHasHandedOff(false);
      return;
    }

    if (!isTerminalLiveRunStatus(status)) {
      setHasHandedOff(false);
      return;
    }

    const transitionedFromActive =
      previous.status != null && !isTerminalLiveRunStatus(previous.status);
    const terminalStatusChanged =
      previous.status != null && previous.status !== status;

    if (transitionedFromActive || terminalStatusChanged) {
      invalidateRunResultsCaches(queryClient, executionId, { runTestId });
      if (transitionedFromActive) {
        setHasHandedOff(true);
      }
      onHandoffRef.current?.({
        executionId,
        previousStatus: previous.status,
        status,
      });
    }
  }, [executionId, status, runTestId, queryClient]);

  const partitionedTrials = useMemo(
    () => partitionTerminalRunTrials(trials),
    [trials],
  );

  const filteredCalls = useMemo(
    () => (calls == null ? null : filterStoppedRunResultCalls(calls, trials)),
    [calls, trials],
  );

  const summary = useMemo(
    () => deriveResultsSummary(run, trials),
    [run, trials],
  );

  return {
    viewMode,
    isTerminal,
    isResultsView: isTerminal,
    hasHandedOff,
    finishedTrials: partitionedTrials.finishedTrials,
    interruptedTrials: partitionedTrials.interruptedTrials,
    notStartedTrials: partitionedTrials.notStartedTrials,
    unfinishedTrials: partitionedTrials.unfinishedTrials,
    filteredCalls,
    summary,
  };
}
