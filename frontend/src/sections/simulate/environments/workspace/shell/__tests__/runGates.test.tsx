import { renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ENV_STATUS } from "../../../myEnvironments.constants";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../workspace.constants";
import { runGatesOf } from "../runGates";

type RunGateInput = Parameters<typeof runGatesOf>[0];

const READY: Omit<RunGateInput, "roleCanRun"> = {
  source: "harness",
  env: {
    id: "env-1",
    status: ENV_STATUS.READY,
    platform: { runTestId: "test-1" },
  },
  envState: { agent: { id: "agent-1" } },
  canRun: true,
  versioningPending: false,
  scenarioCount: 3,
  unscorableCount: 0,
  submission: {
    submitUnconfirmed: false,
    runPending: false,
    runPendingForCurrent: false,
  },
  fromDesign: false,
  addingApprovedSources: false,
  building: false,
  buildNeedsInput: false,
  buildFailed: false,
  detailFailed: false,
  detailLoading: false,
};

const gates = (state: Partial<RunGateInput> = {}) =>
  renderHook(() => {
    const { canRun } = useSimulationAccess();
    return runGatesOf({ ...READY, roleCanRun: canRun, ...state });
  }).result.current;

const allow = (allowed: boolean) =>
  vi.mocked(useSimulationAccess).mockReturnValue({
    canCreate: allowed,
    canEdit: allowed,
    canRun: allowed,
    canUnlockVersion: false,
  });

afterEach(() => allow(true));

describe("as someone who can run", () => {
  it("Run is on in the tabs and the header of a ready environment", () => {
    allow(true);

    const { tabs, header } = gates();

    expect([tabs.canRun, header.canRun]).toEqual([true, true]);
  });

  it.each<[string, Partial<RunGateInput>]>([
    ["every scenario is unscorable", { unscorableCount: 3 }],
    ["there is no scenario", { scenarioCount: 0 }],
    [
      "a run is on its way",
      {
        submission: {
          submitUnconfirmed: false,
          runPending: true,
          runPendingForCurrent: true,
        },
      },
    ],
    [
      "the last run is unconfirmed",
      {
        submission: {
          submitUnconfirmed: true,
          runPending: false,
          runPendingForCurrent: false,
        },
      },
    ],
    ["the versions are still loading", { versioningPending: true }],
  ])("Run is off everywhere while %s", (_, state) => {
    allow(true);

    const { tabs, header } = gates(state);

    expect([tabs.canRun, header.canRun]).toEqual([false, false]);
  });

  it("only the header's Run waits for the details", () => {
    allow(true);

    const { tabs, header } = gates({ detailLoading: true });

    expect([tabs.canRun, header.canRun]).toEqual([true, false]);
    expect(header.reason).toBe(WORKSPACE_COPY.runBlocked.detailLoading);
  });
});

describe("as a Viewer", () => {
  it.each<[string, Partial<RunGateInput>]>([
    ["a ready environment", {}],
    ["one still building", { building: true }],
    ["one whose build failed", { buildFailed: true }],
    ["one without scenarios", { scenarioCount: 0 }],
  ])("Run is off on %s, for the reason a Viewer can act on", (_, state) => {
    allow(false);

    const { tabs, header } = gates(state);

    expect([tabs.canRun, header.canRun]).toEqual([false, false]);
    expect([tabs.reason, header.reason]).toEqual([
      WORKSPACE_COPY.viewer.run,
      WORKSPACE_COPY.viewer.run,
    ]);
  });
});
