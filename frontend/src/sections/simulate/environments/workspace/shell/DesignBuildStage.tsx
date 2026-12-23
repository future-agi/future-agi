import type { ComponentProps, ComponentType } from "react";
import { useNavigate } from "react-router-dom";
import { Box } from "@mui/material";

import { paths } from "src/routes/paths";
import {
  designOf,
  stageOutputsToWorld,
} from "src/api/simulate-environments/environment";
import type { useBuildProgress } from "src/api/simulate-environments/buildProgress";
import BuildingStage from "../../buildEnvironment/building/BuildingStage";
import DesignWorkspaceJs from "../../design/DesignWorkspace";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { APPLYING_SOURCES_STAGE } from "../../myEnvironments.constants";
import SourceReviewPanelJs from "../sources/SourceReviewPanel";
import DesignProgressPanel from "./DesignProgressPanel";
import type { DesignStage } from "./designStage";
import type { SourceReviewStage } from "./useSourceReviewStage";
import type {
  WorkspaceChat,
  WorkspaceDesign,
  WorkspaceEnv,
  WorkspaceJobMetadata,
  WorkspaceJobQuery,
} from "./workspaceShell.types";

// Its `= null` defaults read as the type `null` from here.
const DesignWorkspace = DesignWorkspaceJs as unknown as ComponentType<
  Omit<
    ComponentProps<typeof DesignWorkspaceJs>,
    "typeAsk" | "reviewChatEmpty" | "reviewChatFrozenReason" | "agent"
  > & {
    typeAsk: DesignStage["typeAsk"];
    reviewChatEmpty?: string;
    reviewChatFrozenReason?: string;
    agent: { definitionId: string; versionId: string } | null;
  }
>;
// Its rest props leave every prop untyped and the ones left out here required.
const SourceReviewPanel = SourceReviewPanelJs as unknown as ComponentType<{
  compact: boolean;
  reviewId: string;
  ownerId: string;
  canEdit: boolean;
  defaultPersonalDataMode?: string;
  acceptLabel: string;
  onApprovalStateChange: SourceReviewStage["onStandalonePanelState"];
  serverApplying: boolean;
  onAccepted: () => void;
  onCancelled: () => void;
  onDismiss: () => void;
}>;

interface DesignBuildStageProps {
  envId: string;
  env: WorkspaceEnv;
  envState: ComponentProps<typeof BuildingStage>["envState"];
  patch: ComponentProps<typeof BuildingStage>["patch"];
  chat: WorkspaceChat;
  jobQuery: WorkspaceJobQuery;
  progress: ReturnType<typeof useBuildProgress>;
  review: SourceReviewStage;
  // The design's open questions, and whether the builder is still drafting it.
  question: DesignStage["question"];
  typeAsk: DesignStage["typeAsk"];
  drafting: boolean;
  buildFailed: boolean;
}

/**
 * Before the build strip takes over: the sources to review, the design being
 * drafted or waiting for an answer, or the build of a client environment.
 */
export default function DesignBuildStage({
  envId,
  env,
  envState,
  patch,
  chat,
  jobQuery,
  progress,
  review,
  question,
  typeAsk,
  drafting,
  buildFailed,
}: DesignBuildStageProps) {
  const navigate = useNavigate();
  const { canEdit } = useSimulationAccess();
  const metadata: WorkspaceJobMetadata = jobQuery.data?.job?.metadata || {};
  const design: WorkspaceDesign | null = designOf(metadata);
  const designJob = design ? jobQuery.data : null;
  const {
    reviewId,
    reviewStage,
    standaloneSourceState,
    onStandalonePanelState,
    refreshAfterSourceSettle,
  } = review;

  if (
    question ||
    drafting ||
    (reviewId && reviewStage) ||
    (design && buildFailed)
  ) {
    return (
      <DesignWorkspace
        envId={envId}
        chat={chat}
        canEdit={canEdit}
        question={question}
        typeAsk={typeAsk || null}
        drafting={drafting}
        progress={<DesignProgressPanel designJob={designJob} />}
        requirements={design?.requirements}
        modality={design?.modality}
        sourceReviewId={reviewId}
        designBuild={Boolean(design)}
        reviewChatEmpty={standaloneSourceState?.chatEmptyMessage}
        reviewChatFrozenReason={standaloneSourceState?.chatFrozenReason}
        agent={
          metadata.agent_definition_id && metadata.agent_version_id
            ? {
                definitionId: metadata.agent_definition_id,
                versionId: metadata.agent_version_id,
              }
            : null
        }
        review={
          reviewId && reviewStage ? (
            <SourceReviewPanel
              compact
              reviewId={reviewId}
              ownerId={envId}
              canEdit={canEdit}
              defaultPersonalDataMode={design?.personal_data_mode}
              acceptLabel={
                design
                  ? "Approve sources and design environment"
                  : "Approve sources and start build"
              }
              onApprovalStateChange={onStandalonePanelState}
              serverApplying={Boolean(
                metadata.source_review?.applying ||
                  jobQuery.data?.status?.stage === APPLYING_SOURCES_STAGE,
              )}
              onAccepted={() => jobQuery.refetch()}
              onCancelled={refreshAfterSourceSettle}
              onDismiss={() =>
                navigate(paths.dashboard.simulate.environments.root)
              }
            />
          ) : null
        }
      />
    );
  }

  // Real derived world from the running job's stage outputs (never the MOCK_WORLD
  // overlay) — the sandbox hero shows real tools/rules/tables as they land, a
  // neutral skeleton before.
  const derivedWorld = stageOutputsToWorld(progress.job?.stage_outputs || []);
  return (
    <Box sx={{ flex: 1, minHeight: 0, overflow: "hidden" }}>
      <BuildingStage
        progress={progress}
        design={design}
        conversation={designJob?.conversation}
        chat={chat}
        env={env}
        envState={envState}
        patch={patch}
        primed={false}
        source={env.name}
        world={derivedWorld}
      />
    </Box>
  );
}
