import {
  RL_COMPARE_MAX,
  RL_RUNS_COPY,
} from "src/sections/simulate/environments/workspace/rl/rl.constants";
import { RL_TRAINING_COPY } from "./rlTraining.constants";

export const NO_PICKS = { all: false, picks: [] };

export const pickOf = (run, group) => ({
  id: run.id,
  name: run.name,
  kind: run.kind,
  state: run.state,
  heldOut: run.heldOut,
  trains: run.trains,
  startedAt: run.startedAt,
  lockId: run.lock?.id,
  group,
});

export const pagePicksOf = (groups) =>
  groups.flatMap((group) =>
    group.runs
      .filter((run) => run.kind !== "untagged")
      .map((run) => pickOf(run, group)),
  );

const isBeingTested = ({ heldOut }) => heldOut?.state === "running";

export const canDelete = (run) =>
  run.kind === "labelled" && run.state !== "running" && !isBeingTested(run);

export const isPicked = ({ all, picks }, run) =>
  picks.some((one) => one.id === run.id) !== all && (!all || canDelete(run));

export const setPicked = ({ all, picks }, runs, wanted) => {
  const ids = new Set(runs.map((one) => one.id));
  const others = picks.filter((one) => !ids.has(one.id));
  return { all, picks: wanted === all ? others : [...others, ...runs] };
};

export const compareBlock = ({ all, picks }, { anyLock = false } = {}) => {
  if (all) return RL_TRAINING_COPY.pick.allSelected;
  if (picks.length < 2) return RL_RUNS_COPY.pick;
  if (picks.length > RL_COMPARE_MAX) return RL_RUNS_COPY.compareMax;
  const [first] = picks;
  const { group } = first;
  if (picks.some((one) => one.group.environmentId !== group.environmentId))
    return RL_TRAINING_COPY.pick.otherEnvironment;
  if (picks.some((one) => one.trains !== first.trains))
    return RL_RUNS_COPY.otherKind;
  if (group.isReady) return "";
  if (picks.some((one) => !one.lockId)) return RL_TRAINING_COPY.pick.noAttempts;
  if (picks.some((one) => one.lockId !== first.lockId))
    return RL_TRAINING_COPY.pick.otherLock;
  if (!anyLock && first.lockId !== group.lock?.id)
    return RL_TRAINING_COPY.pick.notActiveLock;
  return "";
};

export const deleteBlock = (run, canEdit) => {
  if (!canEdit) return RL_TRAINING_COPY.delete.viewer;
  if (run.kind !== "labelled")
    return RL_TRAINING_COPY.delete[run.kind] ?? RL_TRAINING_COPY.delete.hosted;
  if (run.state === "running") return RL_TRAINING_COPY.delete.running;
  return isBeingTested(run) ? RL_TRAINING_COPY.delete.testing : "";
};

export const deletePicksBlock = (runs, canEdit) => {
  if (!canEdit) return RL_TRAINING_COPY.delete.viewer;
  if (runs.some(canDelete)) return "";
  if (runs.length === 1) return deleteBlock(runs[0], canEdit);
  return runs.every((run) => run.kind === "labelled" && !isBeingTested(run))
    ? RL_TRAINING_COPY.delete.noneRunning
    : RL_TRAINING_COPY.delete.noneAllowed;
};

export const pickBlock = (run, { all }) => {
  if (run.kind === "untagged") return RL_TRAINING_COPY.pick.untagged;
  return all ? deleteBlock(run, true) : "";
};
