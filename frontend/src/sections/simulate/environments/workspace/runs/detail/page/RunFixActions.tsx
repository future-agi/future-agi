import { Box, Button, CircularProgress, Tooltip } from "@mui/material";

import Iconify from "src/components/iconify";
import ViewerLock from "../../../../components/ViewerLock";
import useSimulationAccess from "../../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../../workspace.constants";
import { FIX_WITH_CODING_AGENT_HINT } from "../fixmyagent/codingAgentBrief";
import FixWithCodingAgentButton from "../fixmyagent/FixWithCodingAgentButton";
import type { RunIdentity } from "./runPage.types";
import type { RunFix } from "./useRunFix";

interface RunFixActionsProps {
  fix: RunFix;
  identity: RunIdentity | null;
  live: boolean;
}

/** The header's ways to work on the run's failures. */
export default function RunFixActions({
  fix,
  identity,
  live,
}: RunFixActionsProps) {
  const access = useSimulationAccess();
  const {
    importedCount,
    debugChecking,
    debugBlocked,
    debugBlockedReasonId,
    showDebugBlockedReason,
    debugTooltip,
  } = fix;

  return (
    <>
      {fix.canOfferEpoch && (
        <ViewerLock locked={!access.canRun} title={WORKSPACE_COPY.viewer.run}>
          <Tooltip
            describeChild
            title={
              !access.canRun
                ? ""
                : importedCount
                  ? `Starts an epoch from the ${importedCount} failing scenario${importedCount === 1 ? "" : "s"} that came from imported evidence.`
                  : "Start from this run’s failing scenarios without requesting a diagnosis."
            }
          >
            <Button
              variant="outlined"
              size="small"
              disabled={!access.canRun}
              onClick={fix.launchFromHeader}
              startIcon={
                <Iconify icon="solar:magic-stick-3-linear" width={14} />
              }
            >
              Run Epoch
            </Button>
          </Tooltip>
        </ViewerLock>
      )}
      {fix.canOfferCodingAgent && (
        <Tooltip describeChild title={FIX_WITH_CODING_AGENT_HINT}>
          <FixWithCodingAgentButton onClick={fix.openBrief} />
        </Tooltip>
      )}
      {!identity?.fixRun && (
        <ViewerLock locked={!access.canRun} title={WORKSPACE_COPY.viewer.run}>
          <Tooltip
            arrow
            describeChild
            placement="bottom-end"
            title={debugTooltip}
          >
            {/* A disabled button takes no focus; its wrapper does, so the reason
            reaches the keyboard and screen readers. */}
            <Box
              component="span"
              tabIndex={debugBlocked ? 0 : undefined}
              aria-describedby={
                showDebugBlockedReason ? debugBlockedReasonId : undefined
              }
              sx={{ display: "inline-flex" }}
            >
              <Button
                variant="contained"
                color="primary"
                size="small"
                onClick={fix.openDebug}
                // Until the run's counts arrive, the rule can't be judged.
                disabled={
                  !access.canRun ||
                  live ||
                  !!debugBlocked ||
                  !identity ||
                  debugChecking
                }
                aria-busy={debugChecking || undefined}
                startIcon={
                  debugChecking ? (
                    <CircularProgress size={14} color="inherit" />
                  ) : (
                    <Iconify icon="solar:magnifer-linear" width={14} />
                  )
                }
              >
                Debug failures
              </Button>
            </Box>
          </Tooltip>
        </ViewerLock>
      )}
    </>
  );
}
