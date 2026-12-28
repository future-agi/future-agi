import type { ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { Button } from "@mui/material";

import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useResumeRun } from "src/api/simulate-environments/rerunScenarios";
import type { LiveRunCountsApi } from "src/generated/api-contracts/api.schemas";
import ViewerLock from "../../../../components/ViewerLock";
import useSimulationAccess from "../../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../../workspace.constants";
import RunAgainMenu from "../RunAgainMenu";
import RunMarkMenu from "./RunMarkMenu";
import RunFixActions from "./RunFixActions";
import type {
  RunIdentity,
  RunPageEnv,
  RunStats,
  StartRun,
} from "./runPage.types";
import { rerunOptionsOf } from "./runPageRules";
import type { RunFix } from "./useRunFix";

interface RunHeaderActionsProps {
  env: RunPageEnv;
  backed: boolean;
  executionId: string;
  identity: RunIdentity | null;
  stats: RunStats;
  live: boolean;
  liveViewAllowed: boolean;
  liveCounts: LiveRunCountsApi | null;
  runStarting: boolean;
  onStartRun?: StartRun;
  // Opens the run's evals; adding one, on an environment without a backend.
  onRunEvals: () => void;
  exportMenu: ReactNode;
  fix: RunFix;
}

/** The run's buttons, shown in whichever header the page has. */
export default function RunHeaderActions({
  env,
  backed,
  executionId,
  identity,
  stats,
  live,
  liveViewAllowed,
  liveCounts,
  runStarting,
  onStartRun,
  onRunEvals,
  exportMenu,
  fix,
}: RunHeaderActionsProps) {
  const navigate = useNavigate();
  const access = useSimulationAccess();
  const resume = useResumeRun(executionId);

  const executionStatus = identity?.executionStatus ?? null;
  const fixRun = identity?.fixRun ?? null;
  const runCost = identity?.cost ?? null;
  // An interrupted run says how far it got and can resume the calls it left.
  const resumeState = identity?.resume;
  const rerunOptions = rerunOptionsOf(identity);

  return (
    <>
      {/* A backed run opens its evals, to grade again or add to; a
      client-only env keeps its store picker. */}
      <ViewerLock
        locked={!backed && !access.canEdit}
        title={WORKSPACE_COPY.viewer.evals}
      >
        <Button
          variant="outlined"
          size="small"
          onClick={onRunEvals}
          // A re-grade reads as running, but its evals stay reachable so the
          // drawer can say why they are locked until grading finishes.
          disabled={
            (!backed && !access.canEdit) ||
            (live && executionStatus !== "evaluating")
          }
          startIcon={
            <Iconify
              icon={
                backed ? "solar:play-circle-linear" : "solar:add-circle-linear"
              }
              width={14}
            />
          }
        >
          {backed ? "Run evals" : "Add evals"}
        </Button>
      </ViewerLock>
      {!fixRun &&
        executionStatus === "completed" &&
        identity?.mark !== undefined && (
          <RunMarkMenu executionId={executionId} mark={identity.mark} />
        )}
      {exportMenu}
      {!liveViewAllowed &&
        resumeState?.resumable &&
        (fixRun ||
          (runCost?.stopped_by !== "run_limit" &&
            runCost?.stopped_by !== "org_limit")) && (
          <ViewerLock locked={!access.canRun} title={WORKSPACE_COPY.viewer.run}>
            <Button
              variant="outlined"
              size="small"
              disabled={!access.canRun || live || resume.isPending}
              startIcon={<Iconify icon="solar:play-linear" width={14} />}
              onClick={() => resume.mutate(undefined)}
            >
              {resume.isPending ? "Resuming…" : "Resume"}
            </Button>
          </ViewerLock>
        )}
      {fixRun?.source_execution_id && executionStatus === "completed" && (
        <Button
          variant="outlined"
          size="small"
          onClick={() =>
            navigate(
              paths.dashboard.simulate.environments.compare(env.id, [
                fixRun.source_execution_id,
                executionId,
              ]),
            )
          }
          startIcon={<Iconify icon="solar:chart-2-linear" width={14} />}
        >
          Compare with original run
        </Button>
      )}
      {!fixRun &&
        (onStartRun ||
          (!!identity &&
            !live &&
            liveViewAllowed &&
            resumeState?.resumable &&
            (resumeState.unfinished ?? 0) > 0)) && (
          <ViewerLock locked={!access.canRun} title={WORKSPACE_COPY.viewer.run}>
            <RunAgainMenu
              executionId={executionId}
              canRun={access.canRun}
              finished={!!identity && !live}
              runStarting={runStarting}
              trials={identity?.trials || 1}
              scenarioIds={identity?.scenarioIds}
              statsFailed={stats?.failed}
              resume={resumeState}
              interruptedCount={liveCounts?.interrupted ?? null}
              notStartedCount={liveCounts?.not_started ?? null}
              onReevaluate={backed ? onRunEvals : undefined}
              onRerun={
                onStartRun
                  ? (only, rerunTrials, keys) =>
                      onStartRun(keys, rerunTrials, {
                        ...rerunOptions,
                        rerun: { sourceRunId: executionId, only },
                      })
                  : undefined
              }
              onStartRun={
                onStartRun
                  ? (keys, rerunTrials) =>
                      onStartRun(keys, rerunTrials, rerunOptions)
                  : undefined
              }
              onStartRunWithCurrentVersions={
                onStartRun
                  ? (keys, rerunTrials) => onStartRun(keys, rerunTrials)
                  : undefined
              }
            />
          </ViewerLock>
        )}
      <RunFixActions fix={fix} identity={identity} live={live} />
    </>
  );
}
