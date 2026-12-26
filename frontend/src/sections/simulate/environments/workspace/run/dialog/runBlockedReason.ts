import { RUN_DIALOG_COPY as COPY } from "../../workspace.constants";
import { named } from "../../agents/agentVersionStatus";
import { TRIALS_COPY, runsProblem } from "../../scenarios/trialsLimits";
import { MAX_LEFT_OUT } from "../useRunPick";
import {
  READY_TO_RUN_COPY,
  RUN_PLAN_COPY,
} from "../readiness/readiness.constants";
import type { RunPlan, RunScope, RunSelection } from "./runDialog.types";

const RUNNER_PREREQ_CODES = new Set([
  "public_base_url_missing",
  "public_base_url_invalid",
  "sandbox_sdk_missing",
  "sandbox_provider_not_configured",
  "simulator_model_not_configured",
]);

// The plan's warnings that this deployment isn't set up to run agents.
const runnerWarningsOf = (plan?: RunPlan) =>
  (plan?.warnings || []).filter((entry) =>
    RUNNER_PREREQ_CODES.has(entry?.code),
  );

export const runnerDocsPath = (plan?: RunPlan) =>
  runnerWarningsOf(plan).find((entry) => entry?.details?.docs_path)?.details
    ?.docs_path;

// With `next` set, a run of unproved cases starts their check or runs them unvalidated, so it isn't held.
export const hasNextStep = (selection?: RunSelection | null) =>
  Boolean(selection?.next && READY_TO_RUN_COPY.nextVerdict[selection.next]);

/** Why a run of these versions and scenarios can't start, in words; null when nothing here stops it. */
export default function runBlockedReason(
  {
    runAll,
    runIds,
    leftOut,
    pickedCount,
    tooManyLeftOut,
    runSplit,
    lockedVersion,
    suite,
    suiteTotal,
    needsMembers,
    selection,
  }: RunScope,
  {
    plan,
    trials,
    maxRuns,
    unscorableKeys,
    liveViewEnabled,
    hasPlanBlockers,
  }: {
    plan?: RunPlan;
    trials: number;
    // The most calls one run may make, when the server says.
    maxRuns?: number;
    unscorableKeys: string[];
    liveViewEnabled: boolean;
    hasPlanBlockers: boolean;
  },
): string | null {
  let blocked: string | null = null;
  if (runAll && runSplit && lockedVersion?.[runSplit] === 0) {
    blocked = COPY.split.empty(runSplit);
  } else if (needsMembers && suiteTotal === 0) {
    blocked = COPY.emptySuite(named(suite));
  } else if (!runAll && pickedCount === 0) {
    blocked = RUN_PLAN_COPY.noneSelected;
  } else if (tooManyLeftOut) {
    blocked = COPY.tooManyLeftOut(MAX_LEFT_OUT);
  }
  // The server caps calls per run; a whole-suite run leaves out what nothing can score, as the workspace sends it.
  const dropped =
    !runIds && !runSplit
      ? unscorableKeys.filter((key) => !leftOut?.includes(key)).length
      : 0;
  if (!blocked && pickedCount)
    blocked = runsProblem(
      selection?.running ?? Math.max(0, pickedCount - dropped),
      trials,
      maxRuns,
    );
  // The server counts the calls (scenarios × trials) and names the cap.
  if (
    !blocked &&
    plan?.calls != null &&
    plan.max_executions != null &&
    plan.calls > plan.max_executions
  )
    blocked = TRIALS_COPY.tooManyRuns(
      plan.calls / plan.trials,
      plan.trials,
      plan.max_executions,
    );
  // Tools that reach production or readiness checks that hold back every selected case.
  const blockedTools = plan ? plan.blocked_tools : [];
  const runnerWarnings = runnerWarningsOf(plan);
  if (
    !blocked &&
    plan &&
    !plan.runnable &&
    (!liveViewEnabled || blockedTools.length > 0 || !hasPlanBlockers)
  ) {
    blocked =
      runnerWarnings.length > 0
        ? runnerWarnings.map((entry) => entry.message).join(" ")
        : plan.blocked_code === "all_cases_blocked"
          ? COPY.allHeld
          : COPY.allBlocked(blockedTools.map((entry) => entry.tool));
  }
  if (
    !blocked &&
    selection &&
    selection.held_back?.count > 0 &&
    selection.running === 0 &&
    !hasNextStep(selection)
  )
    blocked = COPY.allHeld;
  return blocked;
}
