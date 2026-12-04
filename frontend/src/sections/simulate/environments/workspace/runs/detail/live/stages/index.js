import { registerStage } from "../stageFor";
import { LIVE_STAGE_TYPE } from "../stageRegistry.constants";
import CallPlayer from "./CallPlayer";
import ThreadView from "./ThreadView";
import ToolLog from "./ToolLog";

export function registerBuiltInLiveStages() {
  registerStage(LIVE_STAGE_TYPE.CALL, CallPlayer);
  registerStage(LIVE_STAGE_TYPE.CHAT, ThreadView);
  registerStage(LIVE_STAGE_TYPE.TOOL_LOG, ToolLog);
}

registerBuiltInLiveStages();

export { CallPlayer, ThreadView, ToolLog };
