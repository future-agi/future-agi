import { BUILD_STATUS } from "../../myEnvironments.constants";
import { RL_ROW_COPY } from "./rl.constants";

// RL needs a lock and a lock needs a built environment, so RL waits on the build like Run does.
const REASONS = {
  [BUILD_STATUS.BUILDING]: RL_ROW_COPY.building,
  [BUILD_STATUS.NEEDS_INPUT]: RL_ROW_COPY.needsInput,
  [BUILD_STATUS.FAILED]: RL_ROW_COPY.buildStopped,
};

export default function rlNotReadyReason(buildStatus) {
  return REASONS[buildStatus] || null;
}
