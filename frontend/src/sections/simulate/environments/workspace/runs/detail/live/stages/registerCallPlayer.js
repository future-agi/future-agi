import { registerStage } from "../stageFor";
import { LIVE_STAGE_TYPE } from "../stageRegistry.constants";
import CallPlayer from "./CallPlayer";

export function registerCallPlayerStage() {
  registerStage(LIVE_STAGE_TYPE.CALL, CallPlayer);
  return CallPlayer;
}

registerCallPlayerStage();
