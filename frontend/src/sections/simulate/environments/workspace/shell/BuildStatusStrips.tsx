import type { ComponentProps, ComponentType } from "react";
import { Box } from "@mui/material";

import { designOf } from "src/api/simulate-environments/environment";
import { firstErrorOf } from "src/sections/simulate/components/logs";
import { paths } from "src/routes/paths";
import type {
  CapacityQueueApi,
  HarnessEnvironmentDetailApi,
} from "src/generated/api-contracts/api.schemas";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import {
  BUILD_AGENT_TYPE_PARAM,
  BUILD_PARAM,
  REPLACES_PARAM,
} from "../../buildDrawer/buildDraft";
import { hostedWayFor } from "../../hostedPlatforms";
import BuildStoppedStripJs from "../BuildStoppedStrip";
import { HELD_FOR_CHECK_STAGE } from "../buildSteps";
import BuildStripJs from "../designReview/BuildStrip";
import ReviewSources from "../designReview/ReviewSources";
import type { BuildLogs } from "./useBuildLogs";
import type { BuildSteps } from "./useBuildSteps";
import type { SourceReviewStage } from "./useSourceReviewStage";
import type {
  WorkspaceDesign,
  WorkspaceEnv,
  WorkspaceJob,
  WorkspaceJobMetadata,
} from "./workspaceShell.types";

// Their `= null` defaults read as the type `null` from here.
const BuildStrip = BuildStripJs as unknown as ComponentType<
  Omit<ComponentProps<typeof BuildStripJs>, "capacityQueue"> & {
    capacityQueue: CapacityQueueApi | null;
  }
>;
const BuildStoppedStrip = BuildStoppedStripJs as unknown as ComponentType<
  Omit<
    ComponentProps<typeof BuildStoppedStripJs>,
    "onRetry" | "buildLog" | "newerOffer" | "newBuildHref"
  > & {
    buildLog: BuildLogs["buildLog"];
    newerOffer: BuildSteps["newerOffer"];
    newBuildHref: string | null;
  }
>;

interface BuildStatusStripsProps {
  envId: string;
  // As the page shows it, with the detail's name.
  env: WorkspaceEnv;
  backed: boolean;
  building: boolean;
  job?: WorkspaceJob;
  // Absent until it loads.
  detail?: HarnessEnvironmentDetailApi;
  steps: BuildSteps;
  review: SourceReviewStage;
  buildLogs: BuildLogs;
  onAnswer: () => void;
}

// New build on a stopped hosted build: its way and agent type, and the stopped one to replace.
function newBuildHrefFor(connector: string | undefined, envId: string) {
  const target = hostedWayFor(connector);
  if (!target) return null;
  const q = new URLSearchParams({
    [BUILD_PARAM]: target.way,
    [BUILD_AGENT_TYPE_PARAM]: target.agentType,
    [REPLACES_PARAM]: envId,
  });
  return `${paths.dashboard.simulate.environments.root}?${q}`;
}

/** Above the tabs: the step a running build is on, or where a stopped one ended. */
export default function BuildStatusStrips({
  envId,
  env,
  backed,
  building,
  job,
  detail,
  steps,
  review,
  buildLogs,
  onAnswer,
}: BuildStatusStripsProps) {
  const { canEdit } = useSimulationAccess();
  const jobStatus = job?.status;
  const metadata: WorkspaceJobMetadata = job?.job?.metadata || {};
  const design: WorkspaceDesign | null = designOf(metadata);
  const { buildLog, openBuildLogs } = buildLogs;
  const { stopStep, readsAgent } = steps;
  return (
    <>
      {building && (
        <BuildStrip
          name={env.name}
          step={steps.liveStep}
          stopping={steps.stopping}
          startedAt={steps.buildStartedAt}
          attempt={jobStatus?.attempt}
          readsAgent={readsAgent}
          brief={design?.requirements}
          capacityQueue={jobStatus?.capacity_queue ?? null}
          onOpenLogs={backed ? () => openBuildLogs(null) : undefined}
          heldFor={
            steps.buildStage === HELD_FOR_CHECK_STAGE
              ? metadata.agent_check_hold?.version_label || ""
              : undefined
          }
        />
      )}
      {building && review.sourcedReview && (
        <Box sx={{ px: 2 }}>
          <ReviewSources
            envId={env.id}
            reviewId={review.reviewId}
            items={review.reviewSources}
            canEdit={canEdit}
            waiting={review.designReviewStatus !== "approved"}
            listOnly
          />
        </Box>
      )}
      {stopStep && (
        <BuildStoppedStrip
          envId={envId}
          status={jobStatus}
          publicFailure={jobStatus?.public_failure}
          onAnswer={onAnswer}
          step={stopStep}
          counts={{
            tools: detail?.contract?.tools?.length || 0,
            tables: detail?.world?.tables?.length || 0,
            scenarios: detail?.overview?.scenario_count || 0,
          }}
          credits={job?.consumption?.ai_credits ?? undefined}
          readsAgent={readsAgent}
          designApproved={Boolean(env.designApproved)}
          agentId={env.testSubject?.id}
          buildLog={buildLog}
          onOpenLogs={
            backed
              ? () => openBuildLogs(firstErrorOf(buildLog)?.line?.id || null)
              : undefined
          }
          newerOffer={steps.newerOffer}
          providerImport={detail?.settings?.agent?.mode === "provider_import"}
          newBuildHref={newBuildHrefFor(
            detail?.settings?.agent?.connector,
            envId,
          )}
        />
      )}
    </>
  );
}
