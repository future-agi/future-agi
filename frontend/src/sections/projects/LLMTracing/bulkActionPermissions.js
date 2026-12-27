import { REPLAY_ACTION_ID } from "../SessionsView/ReplaySessions/constants";

export const OBSERVE_WRITE_ACTION_IDS = [
  "dataset",
  "tags",
  "annotation-queue",
  "annotate",
  REPLAY_ACTION_ID,
];

export const OBSERVE_WRITE_NOTICE =
  "Viewers can't change traces or spans. A Member or Admin of this workspace can.";

export function gateObserveWriteActions(actions, canEdit) {
  if (canEdit) return actions;
  return actions.map((action) =>
    OBSERVE_WRITE_ACTION_IDS.includes(action.id)
      ? { ...action, disabled: true, disabledReason: OBSERVE_WRITE_NOTICE }
      : action,
  );
}
