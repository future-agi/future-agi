import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import { LIVE_TRIAL_STATE } from "src/api/simulate-environments/liveRun.constants";
import { LIVE_EVAL_KIND, LIVE_EVAL_KIND_ICON } from "../liveRunView.constants";
import { resetStageRegistry } from "../stageFor";
import LiveRunView from "../LiveRunView";

const NOTHING_DRAWN = { scenarioList: 0, rightPane: 0 };
const { drawn } = vi.hoisted(() => ({
  drawn: { scenarioList: 0, rightPane: 0 },
}));
// Drawn by the scenario list each time it renders.
vi.mock("../LiveScenarioFilterChip", () => ({
  default: () => {
    drawn.scenarioList += 1;
    return null;
  },
}));
// The right pane is the only one that draws an evaluation's icon.
vi.mock("src/components/iconify", () => ({
  default: ({ icon }: { icon: string }) => {
    if (icon === LIVE_EVAL_KIND_ICON[LIVE_EVAL_KIND.EVALUATION])
      drawn.rightPane += 1;
    return null;
  },
}));

const evidence = {
  ...LIVE_VIEW_FIXTURES.trialEvidenceLive,
  evals: [
    {
      id: "eval-1",
      name: "Call resolution",
      kind: LIVE_EVAL_KIND.EVALUATION,
      status: "pending",
    },
  ],
};
const trialEvidence = {
  evidence,
  turns: evidence.turns,
  evals: evidence.evals,
  isFinal: false,
  isLoading: false,
  isRetrying: false,
  error: null,
  refetch: () => {},
};
vi.mock("src/api/simulate-environments/liveRun", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useLiveTrialEvidence: () => trialEvidence,
}));

const { run, trials } = LIVE_VIEW_FIXTURES.snapshotRunning;

// As the run page renders it on every poll: only what changed is a new object.
const polled = (serverNow: string, latestTrials: object[] = trials) => (
  <LiveRunView
    env={{ id: LIVE_VIEW_IDS.environmentId, name: "Customer Support Line" }}
    executionId={LIVE_VIEW_IDS.testExecutionId}
    liveRun={{
      run,
      trials: latestTrials,
      serverNow,
      isTerminal: false,
      isLoading: false,
    }}
    onBack={() => {}}
    stopControlSlot={null}
  />
);

function openRun() {
  const view = render(polled("2026-12-04T10:15:30.000Z"));
  expect(drawn.scenarioList).toBeGreaterThan(0);
  expect(drawn.rightPane).toBeGreaterThan(0);
  Object.assign(drawn, NOTHING_DRAWN);
  return view;
}

beforeEach(() => {
  resetStageRegistry();
  Object.assign(drawn, NOTHING_DRAWN);
});

describe("LiveRunView while the run is polled", () => {
  it("draws neither the scenario list nor the right pane again when nothing changed", () => {
    const { rerender } = openRun();
    rerender(polled("2026-12-04T10:15:32.000Z"));
    expect(drawn).toEqual(NOTHING_DRAWN);
  });

  it("draws only the scenario list again when another scenario moves on", () => {
    const { rerender } = openRun();
    const movedOn = trials.map((trial) =>
      trial.state === LIVE_TRIAL_STATE.QUEUED
        ? { ...trial, state: LIVE_TRIAL_STATE.NOT_STARTED }
        : trial,
    );
    rerender(polled("2026-12-04T10:15:32.000Z", movedOn));
    expect(drawn.scenarioList).toBeGreaterThan(0);
    expect(drawn.rightPane).toBe(0);
  });
});
