import { WORKSPACE_COPY } from "../../workspace.constants";
import { SCENARIOS_COPY } from "../scenarios.constants";
import type { ScenarioEnv } from "./scenariosStep.types";

const LOCK_TOOLTIP = "Fork this environment to edit.";

export interface ScenarioAccess {
  versioningEnabled: boolean;
  isBenchmark: boolean;
  benchmarkLocked: boolean;
  lockedRepeats: number | null;
  // The environment these scenarios' evidence is imported into; null where imports are unavailable.
  evidenceEnvId: string | null;
  held: boolean;
  rowsLocked: boolean;
  editLocked: boolean;
  editHint: string | null;
  rowsLockTooltip: string | null;
  // Why scenarios can't be added, if they can't.
  addLockReason: string | null | undefined;
}

// What this person may do to this environment's scenarios, and why not where they may not.
export function scenarioAccess({
  env,
  locked,
  lockReason,
  canEdit,
}: {
  env: ScenarioEnv;
  locked: boolean;
  lockReason: string | null;
  canEdit: boolean;
}): ScenarioAccess {
  const evidenceEnvId =
    env?.supportsEvidenceImports === false ||
    env?.designBuild ||
    env?.composition
      ? null
      : env?.id;
  const versioningEnabled = Boolean(env?.versioning?.enabled);
  const isBenchmark = Boolean(env?.benchmarkRelease);
  const benchmarkLocked = Boolean(env?.benchmarkRelease?.isLocked);
  const repeats = env?.benchmarkRelease?.repeats ?? 0;
  const lockedRepeats = benchmarkLocked && repeats > 0 ? repeats : null;
  // A locked public benchmark freezes its tasks completely; a composition's suite
  // is a sealed release where the amend route cannot change it, only its chat can.
  const editHint = benchmarkLocked
    ? "Locked public benchmark release — tasks cannot be added, edited, or archived."
    : env?.composition
      ? SCENARIOS_COPY.compositionEditHint
      : null;
  const held = locked || Boolean(lockReason);
  // Its rows can still be selected, to run some of them.
  const rowsLocked = held || !canEdit;
  const editLocked = rowsLocked || Boolean(editHint);
  const rowsLockTooltip = held
    ? lockReason || LOCK_TOOLTIP
    : !canEdit
      ? WORKSPACE_COPY.viewer.scenarios
      : editHint;
  const addLockReason = editLocked
    ? rowsLockTooltip
    : evidenceEnvId
      ? undefined
      : "Evidence imports are unavailable for this environment.";
  return {
    versioningEnabled,
    isBenchmark,
    benchmarkLocked,
    lockedRepeats,
    evidenceEnvId,
    held,
    rowsLocked,
    editLocked,
    editHint,
    rowsLockTooltip,
    addLockReason,
  };
}
