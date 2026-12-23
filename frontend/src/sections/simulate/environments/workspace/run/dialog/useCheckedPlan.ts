import { isVersioningDisabled } from "src/api/simulate-environments/versions";
import type {
  HarnessBlockedToolApi,
  HarnessRunPlanBlockerApi,
  HarnessRunPlanReadinessLineApi,
  HarnessRunWarningApi,
} from "src/generated/api-contracts/api.schemas";
import { planRefusal } from "../runErrors";
import type { RunEnv, RunError, RunPlan } from "./runDialog.types";
import { useRunPlan } from "./runPlanApi";
import type useRunScenarios from "./useRunScenarios";
import type useRunVersions from "./useRunVersions";

// The run plan's warning that saved changes moved what some scenarios are graded on since they were proved.
const CHANGED_SINCE_PROVED = "scenarios_need_revalidation";

/** The server's plan for the versions and scenarios picked now: its warnings, what it blocks and whether it refused. */
export default function useCheckedPlan({
  env,
  open,
  versions,
  scenarios,
  trials,
  liveViewEnabled,
}: {
  env?: RunEnv;
  open?: boolean;
  versions: ReturnType<typeof useRunVersions>;
  scenarios: ReturnType<typeof useRunScenarios>;
  trials: number;
  liveViewEnabled: boolean;
}) {
  const { runAll, runIds, leftOut, runSplit } = scenarios.request;
  const { askKeys, askLeftOut, refused } = scenarios.pick;
  const { splitPlan, splitFailed, splitSettled } = scenarios;
  // No keys reads as the whole suite on the server, so an empty selection asks for no plan.
  const planWanted =
    runAll || (runIds?.length ?? 0) > 0 || leftOut !== undefined;
  const plan = useRunPlan(env?.id, versions.picks, {
    enabled:
      open && versions.versionsReady && planWanted && splitSettled && !refused,
    scenarioKeys: askKeys,
    excludeKeys: askLeftOut,
    split: runSplit,
    trials,
    keepPrevious: true,
  });
  const data: RunPlan | undefined = plan.data;
  const allWarnings: HarnessRunWarningApi[] = data?.warnings || [];
  const refusedPlan: RunError | null =
    planRefusal(plan.error) ||
    (splitFailed ? planRefusal(splitPlan.error) : null);
  const planReadinessLines: HarnessRunPlanReadinessLineApi[] = liveViewEnabled
    ? data?.readiness_lines || []
    : [];
  const planBlockers: HarnessRunPlanBlockerApi[] = liveViewEnabled
    ? data?.blockers || []
    : [];
  // Tools that reach production or readiness checks that hold back every selected case.
  const blockedTools: HarnessBlockedToolApi[] = data ? data.blocked_tools : [];
  return {
    plan,
    planWanted,
    changed: allWarnings.filter((one) => one.code === CHANGED_SINCE_PROVED),
    warnings: allWarnings.filter((one) => one.code !== CHANGED_SINCE_PROVED),
    refusedPlan,
    planFailed:
      plan.isError &&
      !data &&
      !refusedPlan &&
      !splitFailed &&
      !isVersioningDisabled(plan.error),
    planReadinessLines,
    planBlockers,
    hasPlanBlockers: planBlockers.length > 0,
    hasPlanChecks: planReadinessLines.length > 0 || planBlockers.length > 0,
    blockedTools,
  };
}
