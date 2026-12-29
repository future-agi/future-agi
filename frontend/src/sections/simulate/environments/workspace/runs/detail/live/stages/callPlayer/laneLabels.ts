import { CALL_PLAYER_COPY, LIVE_TURN_ROLE } from "../callPlayer.constants";
import type { CallLane, CallTurn } from "./callPlayer.types";

export function hasInlineLabeledLanes(lanes: CallLane[]) {
  return lanes.some(
    (lane) =>
      lane.role === LIVE_TURN_ROLE.WORKER ||
      lane.role === LIVE_TURN_ROLE.SYSTEM,
  );
}

export function speakerDisplayName(turn: CallTurn | null, lanes: CallLane[]) {
  if (!turn) return "";
  if (turn.participant) return turn.participant;
  const matchedLane = lanes.find((lane) => lane.id === turn.laneId);
  if (matchedLane) return matchedLane.label;
  if (turn.role === LIVE_TURN_ROLE.AGENT) {
    return CALL_PLAYER_COPY.defaultAgentLabel;
  }
  if (turn.role === LIVE_TURN_ROLE.WORKER) {
    return CALL_PLAYER_COPY.defaultWorkerLabel;
  }
  if (turn.role === LIVE_TURN_ROLE.SYSTEM) {
    return CALL_PLAYER_COPY.defaultSystemLabel;
  }
  return CALL_PLAYER_COPY.defaultCallerLabel;
}
