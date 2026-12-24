import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import PropTypes from "prop-types";
import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import {
  runCallsQueryOptions,
  runSummaryKey,
} from "src/api/simulate-environments/runCalls";
import { runCostKey } from "src/api/simulate-environments/runCost";
import {
  callDetailKeyPrefix,
  compareRunsKeyPrefix,
  runAnalyticsKey,
} from "src/api/simulate-environments/runEvals";
import { kpisQueryOptions } from "src/hooks/useKpis";
import { LIVE_RUN_VIEW_MODE } from "../runCost.constants";
import {
  RUN_TRIAL_SCOPE,
  buildFinishedOnlyServerFilters,
  deriveResultsSummary,
  deriveTerminalRunStatus,
  filterStoppedRunResultCalls,
  partitionTerminalRunTrials,
  projectFinishedOnlyRunCalls,
  useLiveToResultsHandoff,
} from "../useLiveToResultsHandoff";

const clone = (value) => JSON.parse(JSON.stringify(value));

function createWrapper(queryClient) {
  function Wrapper({ children }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
}

describe("useLiveToResultsHandoff (F17, D9, T20)", () => {
  let queryClient;

  beforeEach(() => {
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  });

  afterEach(() => {
    queryClient.clear();
  });

  it("invalidates summary, calls, analytics, KPIs, cost, and call details in place on live -> completed transition without navigating", () => {
    const executionId = LIVE_VIEW_IDS.testExecutionId;
    const runTestId = LIVE_VIEW_IDS.runTestId;
    const initialHref = window.location.href;
    const pushStateSpy = vi.spyOn(window.history, "pushState");
    const replaceStateSpy = vi.spyOn(window.history, "replaceState");

    const summaryKey = runSummaryKey(executionId);
    const callsKey = runCallsQueryOptions(executionId, { page: 1 }).queryKey;
    const analyticsKey = runAnalyticsKey(executionId);
    const kpisKey = kpisQueryOptions(executionId).queryKey;
    const costKey = runCostKey(executionId);
    const callDetailKey = [...callDetailKeyPrefix, "call-1"];
    const compareKey = [...compareRunsKeyPrefix, executionId];
    const runsListKey = ["run-test-executions", runTestId, 1, 10];

    for (const key of [
      summaryKey,
      callsKey,
      analyticsKey,
      kpisKey,
      costKey,
      callDetailKey,
      compareKey,
      runsListKey,
    ]) {
      queryClient.setQueryData(key, { cached: true });
    }

    const onHandoff = vi.fn();
    const runningSnapshot = clone(LIVE_VIEW_FIXTURES.snapshotRunning);

    const { result, rerender } = renderHook(
      ({ run, trials }) =>
        useLiveToResultsHandoff({
          executionId,
          run,
          trials,
          onHandoff,
        }),
      {
        wrapper: createWrapper(queryClient),
        initialProps: {
          run: runningSnapshot.run,
          trials: runningSnapshot.trials,
        },
      },
    );

    expect(result.current.viewMode).toBe(LIVE_RUN_VIEW_MODE.LIVE);
    expect(result.current.isTerminal).toBe(false);
    expect(result.current.hasHandedOff).toBe(false);

    const completedRun = {
      ...runningSnapshot.run,
      status: LIVE_RUN_STATUS.COMPLETED,
    };

    rerender({
      run: completedRun,
      trials: runningSnapshot.trials,
    });

    expect(result.current.viewMode).toBe(LIVE_RUN_VIEW_MODE.RESULTS);
    expect(result.current.isTerminal).toBe(true);
    expect(result.current.isResultsView).toBe(true);
    expect(result.current.hasHandedOff).toBe(true);
    expect(onHandoff).toHaveBeenCalledTimes(1);
    expect(onHandoff).toHaveBeenCalledWith({
      executionId,
      previousStatus: LIVE_RUN_STATUS.RUNNING,
      status: LIVE_RUN_STATUS.COMPLETED,
    });

    for (const key of [
      summaryKey,
      callsKey,
      analyticsKey,
      kpisKey,
      costKey,
      callDetailKey,
      compareKey,
      runsListKey,
    ]) {
      const queryState = queryClient.getQueryState(key);
      expect(queryState?.isInvalidated).toBe(true);
    }

    expect(window.location.href).toBe(initialHref);
    expect(pushStateSpy).not.toHaveBeenCalled();
    expect(replaceStateSpy).not.toHaveBeenCalled();

    pushStateSpy.mockRestore();
    replaceStateSpy.mockRestore();
  });

  it.each([
    LIVE_RUN_STATUS.STOPPED,
    LIVE_RUN_STATUS.STOP_UNCONFIRMED,
    LIVE_RUN_STATUS.CLEANUP_FAILED,
    LIVE_RUN_STATUS.COMPLETED,
    LIVE_RUN_STATUS.FAILED,
    LIVE_RUN_STATUS.INTERRUPTED,
  ])(
    "hands off in place when transitioning from stop_requested to %s",
    (terminalStatus) => {
      const executionId = LIVE_VIEW_IDS.testExecutionId;
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
      const baseRun = {
        ...clone(LIVE_VIEW_FIXTURES.snapshotRunning.run),
        status: LIVE_RUN_STATUS.STOP_REQUESTED,
      };

      const { result, rerender } = renderHook(
        ({ run }) => useLiveToResultsHandoff({ executionId, run }),
        {
          wrapper: createWrapper(queryClient),
          initialProps: { run: baseRun },
        },
      );

      expect(result.current.isTerminal).toBe(false);
      expect(invalidateSpy).not.toHaveBeenCalled();

      rerender({ run: { ...baseRun, status: terminalStatus } });

      expect(result.current.isTerminal).toBe(true);
      expect(result.current.viewMode).toBe(LIVE_RUN_VIEW_MODE.RESULTS);
      expect(result.current.hasHandedOff).toBe(true);
      expect(invalidateSpy).toHaveBeenCalled();
    },
  );

  it("does not trigger redundant handoff invalidation when opening an already-terminal run directly", () => {
    const executionId = LIVE_VIEW_IDS.testExecutionId;
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const completedRun = {
      ...clone(LIVE_VIEW_FIXTURES.snapshotRunning.run),
      status: LIVE_RUN_STATUS.COMPLETED,
    };

    const { result } = renderHook(
      () => useLiveToResultsHandoff({ executionId, run: completedRun }),
      { wrapper: createWrapper(queryClient) },
    );

    expect(result.current.isTerminal).toBe(true);
    expect(result.current.viewMode).toBe(LIVE_RUN_VIEW_MODE.RESULTS);
    expect(result.current.hasHandedOff).toBe(false);
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("supports resume-in-place (stopped -> running -> completed) with fresh handoff invalidation", () => {
    const executionId = LIVE_VIEW_IDS.testExecutionId;
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const baseRun = clone(LIVE_VIEW_FIXTURES.snapshotRunning.run);

    const { result, rerender } = renderHook(
      ({ run }) => useLiveToResultsHandoff({ executionId, run }),
      {
        wrapper: createWrapper(queryClient),
        initialProps: {
          run: { ...baseRun, status: LIVE_RUN_STATUS.STOPPED },
        },
      },
    );

    expect(result.current.isTerminal).toBe(true);
    expect(invalidateSpy).not.toHaveBeenCalled();

    rerender({ run: { ...baseRun, status: LIVE_RUN_STATUS.RUNNING } });
    expect(result.current.isTerminal).toBe(false);
    expect(result.current.hasHandedOff).toBe(false);

    rerender({ run: { ...baseRun, status: LIVE_RUN_STATUS.COMPLETED } });
    expect(result.current.isTerminal).toBe(true);
    expect(result.current.hasHandedOff).toBe(true);
    expect(invalidateSpy).toHaveBeenCalled();
  });

  it("T20: stopped run keeps only finished trials as results; interrupted and not_started are never failed", () => {
    const stoppedTrials = [
      {
        call_execution_id: "call-passed",
        scenario_key: "s1__t1",
        scenario_name: "Passed scenario",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      {
        call_execution_id: "call-failed",
        scenario_key: "s2__t1",
        scenario_name: "Failed scenario",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.FAILED,
      },
      {
        call_execution_id: "call-unmeasured",
        scenario_key: "s3__t1",
        scenario_name: "Unmeasured scenario",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.UNMEASURED,
      },
      {
        call_execution_id: "call-interrupted",
        scenario_key: "s4__t1",
        scenario_name: "Interrupted scenario",
        state: LIVE_TRIAL_STATE.INTERRUPTED,
        verdict: null,
      },
      {
        call_execution_id: "call-not-started",
        scenario_key: "s5__t1",
        scenario_name: "Not started scenario",
        state: LIVE_TRIAL_STATE.NOT_STARTED,
        verdict: null,
      },
    ];

    const partitioned = partitionTerminalRunTrials(stoppedTrials);
    expect(
      partitioned.finishedTrials.map((trial) => trial.call_execution_id),
    ).toEqual(["call-passed", "call-failed", "call-unmeasured"]);
    expect(
      partitioned.interruptedTrials.map((trial) => trial.call_execution_id),
    ).toEqual(["call-interrupted"]);
    expect(
      partitioned.notStartedTrials.map((trial) => trial.call_execution_id),
    ).toEqual(["call-not-started"]);
    expect(partitioned.unfinishedTrials).toHaveLength(2);
    expect(
      partitioned.unfinishedTrials.every((trial) => trial.verdict === null),
    ).toBe(true);

    const summary = deriveResultsSummary(null, stoppedTrials);
    expect(summary).toEqual({
      requested: 5,
      evaluated: 3,
      passed: 1,
      failed: 1,
      notScored: 1,
      interrupted: 1,
      notStarted: 1,
      unfinished: 2,
      scored: 2,
      passRatePct: 50,
      isPartial: true,
    });

    const rawCalls = [
      { id: "call-passed", status: "passed" },
      { id: "call-failed", status: "failed" },
      { id: "call-unmeasured", status: "unmeasured" },
      { id: "call-interrupted", status: "failed" },
      { id: "call-not-started", status: "not_started" },
    ];
    const filteredCalls = filterStoppedRunResultCalls(rawCalls, stoppedTrials);
    expect(filteredCalls.map((call) => call.id)).toEqual([
      "call-passed",
      "call-failed",
      "call-unmeasured",
    ]);
  });

  it("T20: filters interrupted/not_started call rows even without live trials array", () => {
    const calls = [
      { id: "c1", status: "passed" },
      { id: "c2", status: "failed" },
      { id: "c3", status: "unmeasured" },
      { id: "c4", status: "interrupted" },
      { id: "c5", status: "not_started" },
      { id: "c6", status: "cancelled" },
    ];
    expect(filterStoppedRunResultCalls(calls).map((call) => call.id)).toEqual([
      "c1",
      "c2",
      "c3",
    ]);
  });

  it("T20: scopes server filters and projects RunTraceTable groups, status counts, and pagination to finished trials only", () => {
    expect(buildFinishedOnlyServerFilters({}, ["c1", "c2"])).toEqual({
      filters: {
        trial_scope: [RUN_TRIAL_SCOPE.FINISHED],
        call_execution_id: ["c1", "c2"],
      },
      empty: false,
      serverFinishedFiltered: true,
    });
    expect(
      buildFinishedOnlyServerFilters({ call_execution_id: ["c2", "c9"] }, [
        "c1",
        "c2",
      ]),
    ).toEqual({
      filters: {
        trial_scope: [RUN_TRIAL_SCOPE.FINISHED],
        call_execution_id: ["c2"],
      },
      empty: false,
      serverFinishedFiltered: true,
    });
    expect(buildFinishedOnlyServerFilters({}, [])).toEqual({
      filters: { trial_scope: [RUN_TRIAL_SCOPE.FINISHED] },
      empty: true,
      serverFinishedFiltered: true,
    });

    const trials = [
      {
        call_execution_id: "c1",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      {
        call_execution_id: "c2",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.FAILED,
      },
      {
        call_execution_id: "c3",
        state: LIVE_TRIAL_STATE.INTERRUPTED,
        verdict: null,
      },
      {
        call_execution_id: "c4",
        state: LIVE_TRIAL_STATE.NOT_STARTED,
        verdict: null,
      },
    ];
    const tasks = [
      { id: "c1", status: "passed" },
      { id: "c2", status: "failed" },
      { id: "c3", status: "failed" },
      { id: "c4", status: "cancelled" },
    ];
    const groups = [
      {
        label: "Goal A",
        count: 3,
        passed: 1,
        measured: 3,
        passRate: 33,
        rows: [tasks[0], tasks[1], tasks[2]],
      },
      {
        label: "Unstarted Goal",
        count: 1,
        passed: 0,
        measured: 0,
        passRate: null,
        rows: [tasks[3]],
      },
    ];

    const projected = projectFinishedOnlyRunCalls({
      tasks,
      groups,
      count: 4,
      statusCounts: { passed: 1, failed: 2, cancelled: 1 },
      totalPages: 2,
      pageSize: 50,
      trials,
    });

    expect(projected.tasks.map((task) => task.id)).toEqual(["c1", "c2"]);
    expect(projected.groups).toHaveLength(1);
    expect(projected.groups[0].label).toBe("Goal A");
    expect(projected.groups[0].count).toBe(2);
    expect(projected.groups[0].passed).toBe(1);
    expect(projected.groups[0].measured).toBe(2);
    expect(projected.groups[0].passRate).toBe(50);
    expect(projected.groups[0].rows.map((row) => row.id)).toEqual(["c1", "c2"]);
    expect(projected.statusCounts).toEqual({ passed: 1, failed: 1 });
    expect(projected.count).toBe(2);
    expect(projected.totalPages).toBe(1);
  });

  it("T20: keeps authoritative trial_scope=finished filtering above 100 finished trials and preserves done/unmeasured error receipts", () => {
    const scoped = buildFinishedOnlyServerFilters(
      { goal: ["Rebooking"] },
      null,
    );
    expect(scoped).toEqual({
      filters: {
        goal: ["Rebooking"],
        trial_scope: [RUN_TRIAL_SCOPE.FINISHED],
      },
      empty: false,
      serverFinishedFiltered: true,
    });
    expect(scoped.filters.status_not).toBeUndefined();

    // Preserves finished done/unmeasured receipt whose backend outcome is "error"
    // while excluding an unfinished interrupted trial whose backend outcome is also "error".
    const mixedTrials = [
      {
        call_execution_id: "c-pass",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
      },
      {
        call_execution_id: "c-done-error",
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.UNMEASURED,
      },
      {
        call_execution_id: "c-int-error",
        state: LIVE_TRIAL_STATE.INTERRUPTED,
        verdict: null,
      },
    ];
    const mixedTasks = [
      { id: "c-pass", status: "passed" },
      { id: "c-done-error", status: "error" },
      { id: "c-int-error", status: "error" },
    ];
    const mixedProjected = projectFinishedOnlyRunCalls({
      tasks: mixedTasks,
      groups: [
        {
          label: "Rebooking",
          count: 3,
          passed: 1,
          measured: 1,
          passRate: 100,
          rows: mixedTasks,
        },
      ],
      count: 3,
      statusCounts: { passed: 1, error: 2 },
      totalPages: 1,
      pageSize: 50,
      trials: mixedTrials,
    });
    expect(mixedProjected.tasks.map((task) => task.id)).toEqual([
      "c-pass",
      "c-done-error",
    ]);
    expect(mixedProjected.statusCounts).toEqual({ passed: 1, error: 1 });
    expect(mixedProjected.count).toBe(2);

    // Server already applied trial_scope=finished across 50 unfinished + 101 finished calls
    // (including 1 done/unmeasured error receipt), returning count=101, totalPages=3.
    const page1Tasks = Array.from({ length: 50 }, (_, index) => ({
      id: `c-done-${index + 1}`,
      status: index === 0 ? "error" : index % 2 === 0 ? "passed" : "failed",
    }));
    const projected = projectFinishedOnlyRunCalls({
      tasks: page1Tasks,
      groups: [
        {
          label: "Rebooking",
          count: 101,
          passed: 60,
          measured: 100,
          passRate: 60,
          rows: page1Tasks,
        },
      ],
      count: 101,
      statusCounts: { passed: 60, failed: 40, error: 1 },
      totalPages: 3,
      pageSize: 50,
      trials: [],
      serverFinishedFiltered: true,
    });

    expect(projected.count).toBe(101);
    expect(projected.totalPages).toBe(3);
    expect(projected.statusCounts).toEqual({
      passed: 60,
      failed: 40,
      error: 1,
    });
    expect(projected.groups[0].count).toBe(101);
  });

  it("maps endpoint stop runs to stop_requested in deriveTerminalRunStatus even when status is stop_unconfirmed", () => {
    expect(
      deriveTerminalRunStatus({
        status: LIVE_RUN_STATUS.STOP_UNCONFIRMED,
        stop: {
          status: "requested",
          kind: "endpoint",
          requested_at: "2026-12-05T02:02:00Z",
          confirmed_at: null,
        },
      }),
    ).toBe(LIVE_RUN_STATUS.STOP_REQUESTED);

    expect(
      deriveTerminalRunStatus({
        status: LIVE_RUN_STATUS.COMPLETED,
        stop: {
          status: "requested",
          kind: "endpoint",
          requested_at: "2026-12-05T02:02:00Z",
          confirmed_at: null,
        },
      }),
    ).toBe(LIVE_RUN_STATUS.COMPLETED);

    expect(
      deriveTerminalRunStatus({
        status: LIVE_RUN_STATUS.RUNNING,
        stop: {
          status: "unconfirmed",
          kind: "endpoint",
          requested_at: "2026-12-05T02:02:00Z",
          confirmed_at: null,
        },
      }),
    ).toBeNull();

    expect(
      deriveTerminalRunStatus({
        status: LIVE_RUN_STATUS.STOP_REQUESTED,
        stop: {
          status: "requested",
          kind: "sandbox",
          requested_at: "2026-12-05T02:02:00Z",
          confirmed_at: null,
        },
      }),
    ).toBeNull();
  });

  it("projects finishedOnly scenarioStatusCounts from run-wide server totals instead of collapsing to the current page", () => {
    const projected = projectFinishedOnlyRunCalls({
      tasks: [
        { id: "c1", status: "passed", scenarioResult: "passed" },
        { id: "c2", status: "failed", scenarioResult: "failed" },
        { id: "c3", status: "cancelled", scenarioResult: "not_scored" },
        { id: "c4", status: "running", scenarioResult: "running" },
      ],
      groups: [],
      count: 98,
      statusCounts: { passed: 60, failed: 12, inconclusive: 8, running: 15, cancelled: 3 },
      scenarioStatusCounts: {
        passed: 60,
        failed: 12,
        flaky: 3,
        not_scored: 8,
        running: 15,
      },
      totalPages: 2,
      pageSize: 50,
      trials: [
        { call_execution_id: "c1", state: LIVE_TRIAL_STATE.DONE },
        { call_execution_id: "c2", state: LIVE_TRIAL_STATE.DONE },
        { call_execution_id: "c3", state: LIVE_TRIAL_STATE.INTERRUPTED },
        { call_execution_id: "c4", state: LIVE_TRIAL_STATE.INTERRUPTED },
      ],
      serverFinishedFiltered: false,
    });

    expect(projected.tasks.map((task) => task.id)).toEqual(["c1", "c2"]);
    expect(projected.scenarioStatusCounts).toEqual({
      passed: 60,
      failed: 12,
      flaky: 3,
      not_scored: 7,
    });
  });

  it("omits passRatePct while reliability is pending and settles cleanly to scenario or trial pass rate", () => {
    const multiTrialRun = {
      counts: {
        total: 12,
        done: 12,
        passed: 9,
        failed: 3,
        not_scored: 0,
        interrupted: 0,
        not_started: 0,
      },
    };
    const pendingSummary = deriveResultsSummary(multiTrialRun, [], null, {
      reliabilityPending: true,
    });
    expect(pendingSummary.passRatePct).toBeNull();
    expect(pendingSummary.passRatePending).toBe(true);

    const scenarioSummary = deriveResultsSummary(
      multiTrialRun,
      [],
      {
        k: 3,
        scenario_pass_rate: 50,
        scenario_result_counts: {
          passed: 2,
          failed: 1,
          flaky: 1,
          not_scored: 0,
          scored: 4,
        },
      },
      { reliabilityPending: false },
    );
    expect(scenarioSummary.passRatePct).toBe(50);
    expect(scenarioSummary.passRateSource).toBe("scenario");
    expect(scenarioSummary.passRatePending).toBeUndefined();

    const fallbackSummary = deriveResultsSummary(multiTrialRun, [], null, {
      reliabilityPending: false,
    });
    expect(fallbackSummary.passRatePct).toBe(75);
    expect(fallbackSummary.passRatePending).toBeUndefined();
  });
});
