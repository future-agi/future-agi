import { Button } from "@mui/material";
import type { UseQueryResult } from "@tanstack/react-query";

import { LoadingScreen } from "src/components/loading-screen";
import type { HarnessEnvironmentDetailApi } from "src/generated/api-contracts/api.schemas";
import EmptyState from "../../components/EmptyState";
import { BUILD_STATUS } from "../../myEnvironments.constants";
import useWorkspaceTab from "../helpers/useWorkspaceTab";
import { gapsByTab, counts } from "../helpers/workspaceGaps";
import { WORKSPACE_COPY } from "../workspace.constants";
import {
  contractScenariosOf,
  graphDataOf,
  overviewCountsOf,
  overviewWorldOf,
} from "./environmentDetailViews";
import type { RunGates } from "./runGates";
import { WorkspacePanels } from "./typedComponents";
import type { RunPlan } from "./useRunPlan";
import type {
  TabWaits,
  WorkspaceChat,
  WorkspaceEnv,
  WorkspaceEnvState,
} from "./workspaceShell.types";

interface WorkspaceTabContentProps {
  env: WorkspaceEnv;
  // `env` with what the page overlays on it: the detail's name, the composition, the build's status.
  displayEnv: WorkspaceEnv;
  envState: WorkspaceEnvState;
  patch: (changes: object) => void;
  backed: boolean;
  detailQuery: Pick<
    UseQueryResult<HarnessEnvironmentDetailApi>,
    "data" | "isError" | "refetch"
  >;
  locked: boolean;
  chat: WorkspaceChat;
  // A finished turn's save may still be landing.
  chatSaving?: boolean;
  waitsByTab: TabWaits;
  rlOn: boolean;
  runPlan: RunPlan;
  // Whether a run can start from the tabs, and why not.
  runGate: RunGates["tabs"];
  onFork: () => void;
}

export default function WorkspaceTabContent({
  env,
  displayEnv,
  envState,
  patch,
  backed,
  detailQuery,
  locked,
  chat,
  chatSaving,
  waitsByTab,
  rlOn,
  runPlan,
  runGate,
  onFork,
}: WorkspaceTabContentProps) {
  const { tab, setTab } = useWorkspaceTab();
  const backedDetail = backed ? detailQuery.data : undefined;

  // A backed env's tabs all read the detail. Until it lands, or if it fails,
  // the job poll alone would fill them with a guessed channel, no agent, zero
  // counts and sample cards, so the tab area waits for it or offers a retry.
  if (backed && !backedDetail) {
    if (!detailQuery.isError) return <LoadingScreen />;
    return (
      <EmptyState
        icon="solar:danger-triangle-linear"
        title={WORKSPACE_COPY.detailError.title}
        body={WORKSPACE_COPY.detailError.body}
        action={
          // While the retry is in flight the query is no longer in error,
          // so the loading state above takes over from this one.
          <Button
            variant="outlined"
            size="small"
            onClick={() => detailQuery.refetch()}
          >
            {WORKSPACE_COPY.detailError.retry}
          </Button>
        }
      />
    );
  }

  // The tab count, the "no evals" gap and the Runs summary read the
  // applied eval set. For a backed env that set is the detail's
  // evaluations.selected (what the Evals panel shows), not the client store —
  // so overlay it here so the badge, the gap and the Runs summary all match the
  // panel and clear after an add. Scenarios/runs keep their existing sources.
  const backedSelected = backedDetail?.evaluations?.selected;
  const serverEnvState = Array.isArray(backedSelected)
    ? { ...envState, evals: backedSelected }
    : envState;
  const contractChat =
    backed && !chat.frozen && !env.benchmarkRelease?.isLocked
      ? {
          send: chat.send,
          busy: Boolean(
            chat.running ||
              chat.inFlight ||
              chat.waiting ||
              chat.draftsBlocked ||
              chatSaving,
          ),
          live: env.buildStatus === BUILD_STATUS.READY,
        }
      : null;
  const { runDialog } = runPlan;

  return (
    <WorkspacePanels
      env={displayEnv}
      envState={envState}
      serverEnvState={serverEnvState}
      patch={patch}
      tab={tab}
      onTabChange={setTab}
      locked={locked}
      backed={backed}
      onFork={onFork}
      gapsByTab={gapsByTab(env, serverEnvState)}
      counts={counts(
        serverEnvState,
        backedDetail?.overview?.scenario_count ?? undefined,
      )}
      overviewCounts={overviewCountsOf(backedDetail)}
      overviewWorld={overviewWorldOf(backedDetail)}
      graphData={graphDataOf(backedDetail)}
      contractChat={contractChat}
      contractScenarios={contractScenariosOf(backedDetail)}
      rlTraining={rlOn}
      tabWaits={waitsByTab}
      onStartRun={runPlan.startRunFromTab}
      runDialogOpen={runDialog !== null && !runDialog.collapsed}
      runPlan={
        runDialog ? { keys: runDialog.ids, exclude: runDialog.exclude } : null
      }
      trialsInPlan={runPlan.planned}
      onRunPlanKeysChange={runPlan.setRunPlanKeys}
      canRun={runGate.canRun}
      runBlockedReason={runGate.reason}
    />
  );
}
