import { canRunHeader } from "src/api/simulate-environments/environment";
import {
  BENCHMARK_COPY,
  isBenchmarkAwaitingAgent,
} from "../../benchmarks/benchmarkCopy";
import { ENV_STATUS } from "../../myEnvironments.constants";
import { LIVE_RUN_PLAN_COPY } from "../run/liveRunPlan.constants";
import { blockedReason } from "../runBlocked";
import { WORKSPACE_COPY } from "../workspace.constants";

interface RunGateInput {
  source: string | null;
  env: object;
  envState: { agent?: unknown };
  // The status the header shows, with the page's overlays on it.
  shownStatus?: string;
  // Whether the client-side state alone would allow a run.
  canRun: boolean;
  roleCanRun: boolean;
  versioningPending: boolean;
  // The server's count; undefined until the detail loads and on a client environment.
  scenarioCount?: number;
  unscorableCount: number;
  submission: {
    submitUnconfirmed: boolean;
    runPending: boolean;
    runPendingForCurrent: boolean;
  };
  fromDesign: boolean;
  addingApprovedSources: boolean;
  building: boolean;
  buildNeedsInput: boolean;
  buildFailed: boolean;
  detailFailed: boolean;
  detailLoading: boolean;
}

/** Whether Run is on in the tabs and in the header, and the reason each gives when it is off. */
export function runGatesOf({
  source,
  env,
  envState,
  shownStatus,
  canRun,
  roleCanRun,
  versioningPending,
  scenarioCount,
  unscorableCount,
  submission,
  fromDesign,
  addingApprovedSources,
  building,
  buildNeedsInput,
  buildFailed,
  detailFailed,
  detailLoading,
}: RunGateInput) {
  const backed = source === "harness";
  const { submitUnconfirmed, runPending, runPendingForCurrent } = submission;
  // A backed env's run gate reads the server scenario count minus unscorable cases,
  // not the seeded client list, which keeps the count from first load.
  const runnableScenarioCount =
    scenarioCount != null ? Math.max(0, scenarioCount - unscorableCount) : null;
  const unconnectedBenchmark = isBenchmarkAwaitingAgent(env);
  const runnable =
    !unconnectedBenchmark &&
    roleCanRun &&
    canRunHeader(
      source,
      env,
      runnableScenarioCount != null
        ? !!envState.agent && runnableScenarioCount > 0
        : canRun,
      { versioningPending },
    );
  const runReason = (reason: string) =>
    roleCanRun ? reason : WORKSPACE_COPY.viewer.run;
  // Run needs the details too: without them the page can't show what a run
  // would test against, so it waits for them like the tabs do.
  const detailBlock = detailFailed
    ? WORKSPACE_COPY.runBlocked.detailFailed
    : detailLoading
      ? WORKSPACE_COPY.runBlocked.detailLoading
      : null;
  const canRunFromTabs =
    runnable && !runPendingForCurrent && !submitUnconfirmed;

  return {
    runnableScenarioCount,
    tabs: {
      canRun: canRunFromTabs,
      reason: runReason(
        (submitUnconfirmed && LIVE_RUN_PLAN_COPY.submitUnconfirmedBlocked) ||
          (unconnectedBenchmark && BENCHMARK_COPY.connectAgentToRun) ||
          blockedReason(envState, env, backed, runPending, scenarioCount),
      ),
    },
    header: {
      canRun:
        !fromDesign &&
        !building &&
        !buildNeedsInput &&
        !buildFailed &&
        canRunFromTabs &&
        !detailBlock,
      reason: runReason(
        (fromDesign && WORKSPACE_COPY.designTooltip) ||
          (addingApprovedSources && WORKSPACE_COPY.addingSourcesTooltip) ||
          (shownStatus === ENV_STATUS.READING &&
            WORKSPACE_COPY.readingTooltip) ||
          (building && WORKSPACE_COPY.buildingTooltip) ||
          (buildNeedsInput && WORKSPACE_COPY.needsInputTooltip) ||
          (buildFailed && WORKSPACE_COPY.failedTooltip) ||
          (submitUnconfirmed && LIVE_RUN_PLAN_COPY.submitUnconfirmedBlocked) ||
          detailBlock ||
          (unconnectedBenchmark && BENCHMARK_COPY.connectAgentToRun) ||
          blockedReason(
            envState,
            env,
            backed,
            runPendingForCurrent,
            scenarioCount,
          ),
      ),
    },
  };
}

export type RunGates = ReturnType<typeof runGatesOf>;
