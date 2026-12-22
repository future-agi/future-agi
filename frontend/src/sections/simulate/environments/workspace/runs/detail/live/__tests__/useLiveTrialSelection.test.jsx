import { act, renderHook } from "@testing-library/react";
import PropTypes from "prop-types";
import { MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it } from "vitest";

import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";

import {
  LIVE_SCENARIO_COPY,
  LIVE_TRIAL_QUERY_PARAM,
} from "../liveScenarioList.constants";
import useLiveTrialSelection, {
  findAutoFollowTrial,
  findRunningTrial,
} from "../useLiveTrialSelection";

function makeTrial(overrides = {}) {
  return {
    call_execution_id: "trial-1",
    scenario_id: "scen-1",
    scenario_key: "refund__t1",
    scenario_name: "Eligible refund request",
    persona_label: "Calm returning customer",
    trial_index: 1,
    critical: false,
    state: LIVE_TRIAL_STATE.QUEUED,
    verdict: null,
    ended_reason: null,
    started_at: null,
    ended_at: null,
    turn_count: 0,
    ...overrides,
  };
}

function createRouterWrapper(initialEntry = "/runs/1") {
  function Wrapper({ children }) {
    return (
      <MemoryRouter initialEntries={[initialEntry]}>{children}</MemoryRouter>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node.isRequired };
  return Wrapper;
}

function useSelectionWithLocation(trials, options = {}) {
  const selection = useLiveTrialSelection({ trials, ...options });
  const location = useLocation();
  return { selection, search: location.search };
}

describe("findRunningTrial / findAutoFollowTrial", () => {
  it("prefers preferredTrialId while it remains running to prevent concurrent jitter", () => {
    const firstRunning = makeTrial({
      call_execution_id: "run-a",
      state: LIVE_TRIAL_STATE.RUNNING,
    });
    const secondRunning = makeTrial({
      call_execution_id: "run-b",
      state: LIVE_TRIAL_STATE.RUNNING,
    });

    expect(findRunningTrial([firstRunning, secondRunning], "run-b")).toBe(
      secondRunning,
    );
    expect(findRunningTrial([firstRunning, secondRunning], "done-a")).toBe(
      firstRunning,
    );
  });

  it("prioritizes running -> grading -> latest finished -> first queued", () => {
    const passedEarly = makeTrial({
      call_execution_id: "passed-early",
      state: LIVE_TRIAL_STATE.DONE,
      verdict: LIVE_TRIAL_VERDICT.PASSED,
      ended_at: "2026-12-04T10:12:30.000Z",
    });
    const failedLater = makeTrial({
      call_execution_id: "failed-later",
      state: LIVE_TRIAL_STATE.DONE,
      verdict: LIVE_TRIAL_VERDICT.FAILED,
      ended_at: "2026-12-04T10:14:00.000Z",
    });
    const gradingTrial = makeTrial({
      call_execution_id: "grading-1",
      state: LIVE_TRIAL_STATE.GRADING,
    });
    const runningTrial = makeTrial({
      call_execution_id: "running-1",
      state: LIVE_TRIAL_STATE.RUNNING,
    });
    const queuedTrial = makeTrial({
      call_execution_id: "queued-1",
      state: LIVE_TRIAL_STATE.QUEUED,
    });

    expect(
      findAutoFollowTrial([
        passedEarly,
        gradingTrial,
        runningTrial,
        queuedTrial,
      ]),
    ).toBe(runningTrial);
    expect(findAutoFollowTrial([passedEarly, gradingTrial, queuedTrial])).toBe(
      gradingTrial,
    );
    expect(findAutoFollowTrial([passedEarly, failedLater, queuedTrial])).toBe(
      failedLater,
    );
    expect(findAutoFollowTrial([queuedTrial])).toBe(queuedTrial);
    expect(findAutoFollowTrial([])).toBeNull();
  });
});

describe("useLiveTrialSelection", () => {
  const passedTrial = makeTrial({
    call_execution_id: "call-passed",
    scenario_name: "Eligible refund request",
    state: LIVE_TRIAL_STATE.DONE,
    verdict: LIVE_TRIAL_VERDICT.PASSED,
    ended_at: "2026-12-04T10:13:10.000Z",
    turn_count: 6,
  });
  const runningTrial = makeTrial({
    call_execution_id: "call-running",
    scenario_name: "Cancel annual subscription",
    state: LIVE_TRIAL_STATE.RUNNING,
    verdict: null,
    started_at: "2026-12-04T10:14:25.000Z",
    turn_count: 2,
  });
  const queuedTrial = makeTrial({
    call_execution_id: "call-queued",
    scenario_name: "Update shipping address",
    state: LIVE_TRIAL_STATE.QUEUED,
    verdict: null,
  });

  it("auto-follows the running trial by default and advances when the next trial starts", () => {
    const initialTrials = [passedTrial, runningTrial, queuedTrial];
    const { result, rerender } = renderHook(
      ({ trials }) => useSelectionWithLocation(trials),
      {
        initialProps: { trials: initialTrials },
        wrapper: createRouterWrapper("/runs/1"),
      },
    );

    expect(result.current.selection.selectedTrialId).toBe("call-running");
    expect(result.current.selection.isPinned).toBe(false);
    expect(result.current.selection.isFollowing).toBe(true);
    expect(result.current.selection.canReturnToRunning).toBe(false);

    const nextTrials = [
      passedTrial,
      makeTrial({
        ...runningTrial,
        state: LIVE_TRIAL_STATE.DONE,
        verdict: LIVE_TRIAL_VERDICT.PASSED,
        ended_at: "2026-12-04T10:15:30.000Z",
      }),
      makeTrial({
        ...queuedTrial,
        state: LIVE_TRIAL_STATE.RUNNING,
        started_at: "2026-12-04T10:15:35.000Z",
      }),
    ];

    rerender({ trials: nextTrials });
    expect(result.current.selection.selectedTrialId).toBe("call-queued");
    expect(result.current.selection.isFollowing).toBe(true);
    expect(result.current.selection.canReturnToRunning).toBe(false);
  });

  it("stays on the last followed trial when it moves from running -> grading -> done", () => {
    const { result, rerender } = renderHook(
      ({ trials }) => useSelectionWithLocation(trials),
      {
        initialProps: { trials: [passedTrial, runningTrial] },
        wrapper: createRouterWrapper("/runs/1"),
      },
    );

    expect(result.current.selection.selectedTrialId).toBe("call-running");

    rerender({
      trials: [
        passedTrial,
        makeTrial({ ...runningTrial, state: LIVE_TRIAL_STATE.GRADING }),
      ],
    });
    expect(result.current.selection.selectedTrialId).toBe("call-running");
    expect(result.current.selection.isFollowing).toBe(true);

    rerender({
      trials: [
        passedTrial,
        makeTrial({
          ...runningTrial,
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.PASSED,
        }),
      ],
    });
    expect(result.current.selection.selectedTrialId).toBe("call-running");
    expect(result.current.selection.isFollowing).toBe(false);
  });

  it("pins a clicked trial in ?trial=, preserves other query params, and snaps back on returnToRunning", () => {
    const trials = [passedTrial, runningTrial, queuedTrial];
    const { result } = renderHook(() => useSelectionWithLocation(trials), {
      wrapper: createRouterWrapper("/runs/1?tab=live&env=v2"),
    });

    act(() => {
      result.current.selection.selectTrial("call-passed");
    });

    expect(result.current.selection.selectedTrialId).toBe("call-passed");
    expect(result.current.selection.isPinned).toBe(true);
    expect(result.current.selection.canReturnToRunning).toBe(true);
    expect(result.current.selection.runningTrial?.call_execution_id).toBe(
      "call-running",
    );
    expect(new URLSearchParams(result.current.search).get("tab")).toBe("live");
    expect(new URLSearchParams(result.current.search).get("env")).toBe("v2");
    expect(
      new URLSearchParams(result.current.search).get(LIVE_TRIAL_QUERY_PARAM),
    ).toBe("call-passed");

    act(() => {
      result.current.selection.returnToRunning();
    });

    expect(result.current.selection.selectedTrialId).toBe("call-running");
    expect(result.current.selection.isPinned).toBe(false);
    expect(result.current.selection.canReturnToRunning).toBe(false);
    expect(
      new URLSearchParams(result.current.search).get(LIVE_TRIAL_QUERY_PARAM),
    ).toBeNull();
    expect(new URLSearchParams(result.current.search).get("tab")).toBe("live");
  });

  it("reads an initial ?trial= deep link and reveals returnToRunning when another trial is running", () => {
    const trials = [passedTrial, runningTrial, queuedTrial];
    const { result } = renderHook(() => useSelectionWithLocation(trials), {
      wrapper: createRouterWrapper(
        `/runs/1?${LIVE_TRIAL_QUERY_PARAM}=call-passed`,
      ),
    });

    expect(result.current.selection.selectedTrialId).toBe("call-passed");
    expect(result.current.selection.isPinned).toBe(true);
    expect(result.current.selection.canReturnToRunning).toBe(true);
  });

  it("hides returnToRunning while viewing a pinned running trial and shows it once that trial ends while another runs", () => {
    const secondRunning = makeTrial({
      call_execution_id: "call-running-2",
      scenario_name: "Verify warranty claim",
      state: LIVE_TRIAL_STATE.RUNNING,
    });
    const { result, rerender } = renderHook(
      ({ trials }) => useSelectionWithLocation(trials),
      {
        initialProps: { trials: [runningTrial, secondRunning] },
        wrapper: createRouterWrapper(
          `/runs/1?${LIVE_TRIAL_QUERY_PARAM}=call-running`,
        ),
      },
    );

    expect(result.current.selection.selectedTrialId).toBe("call-running");
    expect(result.current.selection.canReturnToRunning).toBe(false);

    rerender({
      trials: [
        makeTrial({
          ...runningTrial,
          state: LIVE_TRIAL_STATE.DONE,
          verdict: LIVE_TRIAL_VERDICT.PASSED,
        }),
        secondRunning,
      ],
    });

    expect(result.current.selection.selectedTrialId).toBe("call-running");
    expect(result.current.selection.isPinned).toBe(true);
    expect(result.current.selection.canReturnToRunning).toBe(true);
    expect(result.current.selection.runningTrial?.call_execution_id).toBe(
      "call-running-2",
    );
  });

  it("preserves ?trial= while loading, then shows a notice and drops the invalid param once trials load", () => {
    const { result, rerender } = renderHook(
      ({ trials, loading }) => useSelectionWithLocation(trials, { loading }),
      {
        initialProps: { trials: [], loading: true },
        wrapper: createRouterWrapper(
          `/runs/1?tab=live&${LIVE_TRIAL_QUERY_PARAM}=unknown-trial-id`,
        ),
      },
    );

    expect(
      new URLSearchParams(result.current.search).get(LIVE_TRIAL_QUERY_PARAM),
    ).toBe("unknown-trial-id");
    expect(result.current.selection.trialNotFoundNotice).toBeNull();

    rerender({ trials: [passedTrial, runningTrial], loading: false });

    expect(result.current.selection.isPinned).toBe(false);
    expect(result.current.selection.selectedTrialId).toBe("call-running");
    expect(result.current.selection.trialNotFoundNotice).toBe(
      LIVE_SCENARIO_COPY.trialNotFoundNotice,
    );
    expect(
      new URLSearchParams(result.current.search).get(LIVE_TRIAL_QUERY_PARAM),
    ).toBeNull();
    expect(new URLSearchParams(result.current.search).get("tab")).toBe("live");

    act(() => {
      result.current.selection.dismissTrialNotFoundNotice();
    });
    expect(result.current.selection.trialNotFoundNotice).toBeNull();
  });

  it("does not show returnToRunning when no trial is running", () => {
    const { result } = renderHook(
      () =>
        useSelectionWithLocation([
          passedTrial,
          makeTrial({
            call_execution_id: "call-not-started",
            state: LIVE_TRIAL_STATE.NOT_STARTED,
          }),
        ]),
      {
        wrapper: createRouterWrapper(
          `/runs/1?${LIVE_TRIAL_QUERY_PARAM}=call-passed`,
        ),
      },
    );
    expect(result.current.selection.canReturnToRunning).toBe(false);
  });
});
