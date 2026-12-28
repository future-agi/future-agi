import { RUN_DIALOG_COPY as COPY } from "../../workspace.constants";
import { named } from "../../agents/agentVersionStatus";
import { LIVE_RUN_PLAN_COPY } from "../liveRunPlan.constants";
import { RUN_PLAN_COPY } from "../readiness/readiness.constants";
import type { RunPlan, RunScope } from "./runDialog.types";

/** Which scenarios the run takes, in one line; null while they can't be named or the list shows them. */
export const scenarioLine = (
  {
    runAll,
    pickedCount,
    runSplit,
    splitKeys,
    lockedVersion,
    suite,
    suiteId,
    suiteTotal,
    needsMembers,
    selection,
  }: RunScope,
  {
    blocked,
    held,
    plan,
    trials,
    trialsLocked,
    runnable,
    liveViewEnabled,
  }: {
    blocked: string | null;
    held: boolean;
    plan?: RunPlan;
    trials: number;
    // A benchmark release fixes the trials.
    trialsLocked: boolean;
    runnable: number | null;
    liveViewEnabled: boolean;
  },
): string | null => {
  const repeats = trials > 1 ? ` ${COPY.trials(trials)}` : "";
  const lockNote = trialsLocked ? ` · ${COPY.trialsLockedByBenchmark}` : "";
  if (blocked) return null;
  const selectedTotal = !runAll
    ? pickedCount
    : runSplit
      ? splitKeys?.length ?? lockedVersion?.[runSplit]
      : suiteTotal ?? null;
  const describesSelectionOnly =
    liveViewEnabled &&
    (held ||
      (!plan && !selection) ||
      (plan?.held_back ?? 0) > 0 ||
      (selection?.held_back?.count ?? 0) > 0 ||
      (runnable != null &&
        Number.isInteger(runnable) &&
        selectedTotal != null &&
        Number.isInteger(selectedTotal) &&
        runnable < selectedTotal));
  if (!runAll) {
    if (pickedCount == null) return null;
    const line = describesSelectionOnly
      ? LIVE_RUN_PLAN_COPY.selectedScenarios(pickedCount)
      : COPY.selectedScenarios(pickedCount);
    return `${line}${repeats}${lockNote}`;
  }
  if (runSplit) return null;
  if (!suiteId) return null;
  if (!needsMembers) {
    const line = describesSelectionOnly
      ? LIVE_RUN_PLAN_COPY.selectedAllCurrentScenarios(named(suite))
      : COPY.allCurrentScenarios(named(suite));
    return `${line}${repeats}${lockNote}`;
  }
  if (suiteTotal == null) return null;
  const line = describesSelectionOnly
    ? LIVE_RUN_PLAN_COPY.selectedAllScenarios(suiteTotal, named(suite))
    : COPY.allScenarios(suiteTotal, named(suite));
  return `${line}${repeats}${lockNote}`;
};

/**
 * With readiness, the button says how many run; held ones are never sent, so nothing reads "anyway". Run waits on a
 * read or a check in flight; it says so instead of greying out unexplained.
 */
export const runButtonLabel = (
  { pickedCount, selection }: RunScope,
  {
    blocked,
    hasWarnings,
    runnable,
    waiting,
    tryAgain,
    submitting,
  }: {
    blocked: string | null;
    hasWarnings: boolean;
    // How many scenarios the live view says run; null without it.
    runnable: number | null;
    waiting: boolean;
    // The last submit created no run.
    tryAgain: boolean;
    submitting: boolean;
  },
): string => {
  if (submitting) return COPY.starting;
  if (tryAgain) return LIVE_RUN_PLAN_COPY.tryAgain;
  if (waiting) return RUN_PLAN_COPY.waiting;
  if (runnable != null) return COPY.runCount(runnable);
  if (selection && selection.running > 0)
    return COPY.runCount(selection.running);
  // Never offer "Run anyway" when blocked (e.g. 0 scenarios selected) or running 0 scenarios.
  const hasRunnableWarnings =
    hasWarnings && !blocked && pickedCount !== 0 && selection?.running !== 0;
  return hasRunnableWarnings ? COPY.runAnyway : COPY.run;
};
