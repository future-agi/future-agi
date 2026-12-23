import type { ComponentProps, ComponentType } from "react";
import { useMatch, useNavigate } from "react-router-dom";

import { paths } from "src/routes/paths";
import type { HarnessEnvironmentDetailApi } from "src/generated/api-contracts/api.schemas";
import RunDialogJs from "../run/RunDialog";
import useWorkspaceTab, {
  AGENT_VERSIONS_PARAM,
} from "../helpers/useWorkspaceTab";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { EXECUTION_PATTERN } from "./routePatterns";
import type { RunRequest, VersionPicks } from "./runSubmissionApi";
import type { RunPlan } from "./useRunPlan";
import type { WorkspaceEnv, WorkspaceEnvState } from "./workspaceShell.types";

// Its `= null` defaults read as the type `null` from here.
const RunDialog = RunDialogJs as unknown as ComponentType<
  Omit<
    ComponentProps<typeof RunDialogJs>,
    | "initialSeed"
    | "initialMaxCredits"
    | "error"
    | "submitOutcome"
    | "findSubmittedRunError"
    | "executionLimits"
  > & {
    initialSeed: RunRequest["seed"];
    initialMaxCredits: RunRequest["maxCredits"];
    error: RunPlan["submission"]["runErrorForCurrent"];
    submitOutcome: RunPlan["submission"]["unconfirmedSubmission"];
    findSubmittedRunError: RunPlan["submission"]["findErrorForCurrent"];
    executionLimits: {
      // The contract types every agent setting as text.
      callTimeoutSeconds: string | number | null;
      jobMaxDurationSeconds: number | null;
      maxTurns: number | null;
    };
  }
>;

interface WorkspaceRunDialogProps {
  // With its composition on it, for an environment bound to an agent.
  env: WorkspaceEnv;
  envState: WorkspaceEnvState;
  // Absent until it loads and on a client environment.
  detail?: HarnessEnvironmentDetailApi;
  backed: boolean;
  // The scenario keys nothing can score.
  unscorable: Set<string>;
  liveViewEnabled: boolean;
  runPlan: RunPlan;
}

/** The open run plan, shown over the workspace's tabs and over a run's own page. */
export default function WorkspaceRunDialog({
  env,
  envState,
  detail,
  backed,
  unscorable,
  liveViewEnabled,
  runPlan,
}: WorkspaceRunDialogProps) {
  const navigate = useNavigate();
  const { setTab } = useWorkspaceTab();
  const { canEdit } = useSimulationAccess();
  const executionMatch = useMatch(EXECUTION_PATTERN);
  const {
    runDialog,
    setRunDialog,
    setRunPlanKeys,
    openReview,
    changesReviewOpen,
    lockedRepeats,
    submission,
  } = runPlan;
  if (!runDialog) return null;

  const executionLimits = {
    callTimeoutSeconds:
      detail?.settings?.agent?.config?.voice_call_timeout_seconds ?? null,
    jobMaxDurationSeconds:
      detail?.contract?.end_conditions?.max_duration_seconds ??
      env?.endConditions?.max_duration_seconds ??
      null,
    maxTurns:
      detail?.contract?.end_conditions?.max_turns ??
      env?.endConditions?.max_turns ??
      null,
  };

  return (
    <RunDialog
      // Keyed by the re-run's versions and seed, which it reads only when it mounts.
      key={JSON.stringify([runDialog.initialPicks, runDialog.seed])}
      open
      env={env}
      scenarioIds={runDialog.ids}
      excludeIds={runDialog.exclude}
      unscorableKeys={[...unscorable]}
      trials={runDialog.trials || 1}
      // The detail the Evaluations tab reads, so an evaluation added from the plan shows in it at once.
      evaluations={backed ? detail?.evaluations?.selected : envState?.evals}
      suggestedEvaluations={backed ? detail?.evaluations?.suggested : undefined}
      onScenarioIdsChange={setRunPlanKeys}
      onTrialsChange={(trials: number) =>
        setRunDialog((open) => open && { ...open, trials })
      }
      initialPicks={runDialog.initialPicks}
      initialSeed={runDialog.seed}
      initialMaxCredits={runDialog.maxCredits}
      onClose={() => {
        setRunDialog(null);
      }}
      onOpenAgentVersions={() => {
        setRunDialog(null);
        setTab("overview", { [AGENT_VERSIONS_PARAM]: "open" });
      }}
      // The Contract tab lists each worker with its tools; the plan folds to its edge tab, picks kept.
      onViewWorkers={
        executionMatch
          ? undefined
          : () => {
              setTab("contract");
              setRunDialog((open) => open && { ...open, collapsed: true });
            }
      }
      // The run page has no builder chat; the workspace page does.
      onGoToChat={
        executionMatch
          ? () => navigate(paths.dashboard.simulate.environments.detail(env.id))
          : undefined
      }
      onReviewChanges={executionMatch ? undefined : openReview}
      request={runDialog.request}
      overBeside={changesReviewOpen}
      collapsed={Boolean(runDialog.collapsed)}
      onCollapsedChange={(collapsed: boolean) =>
        setRunDialog((open) => open && { ...open, collapsed })
      }
      onSubmit={(
        _overrides: VersionPicks,
        ids: string[] | undefined,
        resolved: VersionPicks,
        seed: string | null,
        split: string | null,
        exclude: string[] | undefined,
        submittedTrials?: number,
        maxCredits?: number | null,
      ) =>
        submission.dispatchRun({
          ids,
          exclude,
          trials: lockedRepeats ?? submittedTrials ?? runDialog.trials,
          // Pin what the user reviewed, even if the server defaults move.
          picks: resolved,
          seed,
          split,
          maxCredits,
          rerun: runDialog.rerun,
        })
      }
      submitting={submission.runPendingForCurrent}
      error={submission.runErrorForCurrent}
      submitOutcome={submission.unconfirmedSubmission}
      onFindSubmittedRun={submission.dispatchFindSubmittedRun}
      findingSubmittedRun={submission.findPendingForCurrent}
      findSubmittedRunError={submission.findErrorForCurrent}
      onOpenRunsTab={() => {
        setRunDialog(null);
        if (executionMatch) {
          navigate(
            `${paths.dashboard.simulate.environments.detail(env.id)}?tab=runs`,
          );
        } else {
          setTab("runs");
        }
      }}
      canEdit={canEdit}
      liveViewEnabled={liveViewEnabled}
      executionLimits={executionLimits}
    />
  );
}
