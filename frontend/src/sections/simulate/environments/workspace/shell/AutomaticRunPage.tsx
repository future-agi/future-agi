import { Alert, Box, Button } from "@mui/material";

import { adaptationRun } from "src/api/simulate-environments/runs";
import WorkspaceHeader from "../WorkspaceHeader";
import useWorkspaceTab from "../helpers/useWorkspaceTab";
import WorkspaceColumn from "./WorkspaceColumn";
import { WorkspacePanels } from "./typedComponents";
import type {
  WorkspaceEnv,
  WorkspaceEnvState,
  WorkspaceJobQuery,
} from "./workspaceShell.types";

interface AutomaticRunPageProps {
  envId: string;
  env: WorkspaceEnv;
  envState: WorkspaceEnvState;
  jobQuery: WorkspaceJobQuery;
}

/**
 * A run being prepared by an adaptation: the Runs tab with that one run, before
 * there is an execution to open.
 */
export default function AutomaticRunPage({
  envId,
  env,
  envState,
  jobQuery,
}: AutomaticRunPageProps) {
  const { setTab } = useWorkspaceTab();
  const pending = adaptationRun(jobQuery.data);
  const pendingEnv = {
    ...env,
    buildingLabel:
      pending.runState === "booting" ? pending.statusLabel : undefined,
    buildingTooltip: pending.statusReason,
    status: pending.runState === "booting" ? "building" : pending.runState,
    buildStatus: ["failed", "cancelled"].includes(pending.runState)
      ? "failed"
      : "building",
    awaitingApproval: false,
    adaptationJobId: envId,
    platform: {},
  };
  const pendingState = { ...envState, runs: [pending] };
  return (
    <WorkspaceColumn>
      <WorkspaceHeader
        env={pendingEnv}
        envState={pendingState}
        canRun={false}
        runBlockedReason={pending.statusReason}
        locked
        backed
      />
      {jobQuery.error && (
        <Alert
          severity="warning"
          action={
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              onClick={() => jobQuery.refetch()}
            >
              Try again
            </Button>
          }
        >
          {
            "Couldn't refresh this run's status. The job continues on the server."
          }
        </Alert>
      )}
      <Box sx={{ flex: 1, minHeight: 0 }}>
        <WorkspacePanels
          env={pendingEnv}
          envState={pendingState}
          tab="runs"
          onTabChange={setTab}
          locked
          buildMode
          tabWaits={Object.fromEntries(
            ["overview", "world", "scenarios", "evals"].map((id) => [
              id,
              { phase: "adaptation" },
            ]),
          )}
        />
      </Box>
    </WorkspaceColumn>
  );
}
