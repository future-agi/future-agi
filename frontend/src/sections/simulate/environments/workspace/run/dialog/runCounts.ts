import type { HarnessSuiteMemberApi } from "src/generated/api-contracts/api.schemas";
import type { RunPlan, RunScope } from "./runDialog.types";

const isCount = (value: unknown): value is number => Number.isInteger(value);

/** How many scenarios the run sends once what is held back is left out; null while nothing says. */
export const runnableScenarioCount = (
  { selection, runAll, pickedCount, runSplit, splitKeys, suiteTotal }: RunScope,
  { held, plan, trials }: { held: boolean; plan?: RunPlan; trials: number },
): number | null => {
  const running = selection?.running;
  const conversations = plan?.conversations;
  if (held) return 0;
  if (isCount(running)) return running;
  if (isCount(conversations) && trials > 0)
    return Math.floor(conversations / trials);
  if (!runAll && isCount(pickedCount))
    return Math.max(0, pickedCount - (plan?.held_back ?? 0));
  if (runAll && runSplit && Array.isArray(splitKeys))
    return Math.max(0, splitKeys.length - (plan?.held_back ?? 0));
  if (isCount(suiteTotal))
    return Math.max(0, suiteTotal - (plan?.held_back ?? 0));
  return null;
};

export const conversationsCount = (
  { selection }: RunScope,
  {
    held,
    plan,
    trials,
    runnable,
  }: {
    held: boolean;
    plan?: RunPlan;
    trials: number;
    runnable: number | null;
  },
): number | null => {
  const running = selection?.running;
  const conversations = plan?.conversations;
  if (held) return 0;
  if (isCount(running)) return running * trials;
  if (isCount(conversations)) return conversations;
  if (runnable != null) return runnable * trials;
  return null;
};

/** How many scenarios the trials multiply: the server's count once readiness has one, else the picked keys. */
export const trialsScenarioCount = ({ selection, pickedCount }: RunScope) => {
  const running = selection?.running;
  return isCount(running) ? running : pickedCount;
};

/** The calls the run makes; null until its scenarios are known. */
export const totalRunCalls = (
  scope: RunScope,
  { listed, trials }: { listed?: HarnessSuiteMemberApi[]; trials: number },
): number | null => {
  const { runAll, runIds, runSplit, splitKeys, lockedVersion } = scope;
  const scenarioCount = trialsScenarioCount(scope);
  const splitCount = runSplit
    ? splitKeys?.length ?? lockedVersion?.[runSplit]
    : null;
  const effectiveScenarioCount =
    scenarioCount ??
    (!runAll && runIds ? runIds.length : splitCount || listed?.length || null);
  return effectiveScenarioCount != null && effectiveScenarioCount > 0
    ? effectiveScenarioCount * trials
    : null;
};

/** How many scenarios are asked for, held back or not. */
export const askedScenarioCount = ({
  selection,
  runAll,
  pickedCount,
  runSplit,
  splitKeys,
  lockedVersion,
  suiteTotal,
}: RunScope): number => {
  const requested = selection?.requested;
  if (isCount(requested)) return requested;
  if (!runAll && isCount(pickedCount)) return pickedCount;
  if (runAll && runSplit)
    return splitKeys?.length ?? lockedVersion?.[runSplit] ?? 0;
  return isCount(suiteTotal) ? suiteTotal : 0;
};
