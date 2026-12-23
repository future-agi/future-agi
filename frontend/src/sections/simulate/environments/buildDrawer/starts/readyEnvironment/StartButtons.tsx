import { Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import ViewerLock from "../../../components/ViewerLock";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../../workspace/workspace.constants";
import { BTN_SX } from "../../drawerStyles";
import type { runRulesOf } from "./agentFitRules";
import type { StartMode } from "./readyWorldRequests";

interface StartButtonsProps {
  lockedBenchmark: boolean;
  /** The fit isn't ready to start from, or a start is under way. */
  waiting: boolean;
  rules: ReturnType<typeof runRulesOf>;
  onStart: (mode: StartMode) => void;
}

/** Adapt the environment to the agent first, or run the measurable cases straight away. */
export default function StartButtons({
  lockedBenchmark,
  waiting,
  rules,
  onStart,
}: StartButtonsProps) {
  const { canEdit, canRun } = useSimulationAccess();
  return (
    <>
      <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
        <Tooltip
          arrow
          title={
            canEdit && rules.noAgentTools
              ? "This agent has no tools of its own to pair with this world's. Add tools to it, or choose another agent."
              : ""
          }
        >
          <span>
            <Button
              variant="outlined"
              size="small"
              color="inherit"
              disabled={waiting || !canEdit || rules.noAgentTools}
              onClick={() => onStart("review")}
              sx={{ ...BTN_SX, whiteSpace: "nowrap" }}
            >
              {lockedBenchmark ? "Connect agent" : "Adapt to my agent"}
            </Button>
          </span>
        </Tooltip>
      </ViewerLock>
      <ViewerLock
        locked={!canEdit || !canRun}
        title={WORKSPACE_COPY.viewer[canEdit ? "run" : "create"]}
      >
        <Tooltip arrow title={canEdit && canRun ? rules.runTip : ""}>
          <span>
            <Button
              variant="contained"
              size="small"
              color="primary"
              disabled={waiting || rules.cannotRun || !canEdit || !canRun}
              onClick={() => onStart("run")}
              startIcon={<Iconify icon="solar:play-bold" width={13} />}
              sx={{ ...BTN_SX, whiteSpace: "nowrap" }}
            >
              {rules.runLabel}
            </Button>
          </span>
        </Tooltip>
      </ViewerLock>
    </>
  );
}
