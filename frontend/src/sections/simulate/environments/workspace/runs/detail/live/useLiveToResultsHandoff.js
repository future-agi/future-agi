import { useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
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
import { stopChipOf } from "../../runStop";
import {
  LIVE_RUN_VIEW_MODE,
  TERMINAL_RUN_STATUS_META,
} from "./runCost.constants";

const EMPTY_LIST = Object.freeze([]);

const NON_FINISHED_CALL_STATUSES = new Set([
  LIVE_TRIAL_STATE.QUEUED,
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
export function deriveTerminalRunStatus(run) {
  if (run?.status && TERMINAL_RUN_STATUS_META[run.status]) {
    return run.status;
  }
  const fromStop = stopChipOf(run?.stop);
  if (fromStop && TERMINAL_RUN_STATUS_META[fromStop]) {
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

/**
 * Derives consistent results header counts and pass rate from run counts or trials.
 * Unfinished and unmeasured trials never penalize the agent pass rate.
 * @param {Object | null | undefined} run
 * @param {Array<Object>} trials
 */
export function deriveResultsSummary(run, trials = EMPTY_LIST) {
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
    return {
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
    };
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

  return {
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
  };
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
