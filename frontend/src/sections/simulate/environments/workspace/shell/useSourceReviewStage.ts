import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { designOf } from "src/api/simulate-environments/environment";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import { useEnvironmentSourceReview } from "src/api/simulate-environments/sourceImports";
import { designReviewKey } from "src/api/simulate-environments/designReview";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";

import {
  DESIGN_STATE,
  SOURCE_REVIEW_STAGES,
} from "../../myEnvironments.constants";
import useDesignReviewControllerJs from "../designReview/useDesignReviewController";
import { resolveSourceReviewState as resolveSourceReviewStateJs } from "../designReview/designReview.utils";
import type {
  JobSourceReview,
  ReviewSource,
  WorkspaceEnv,
  WorkspaceJobMetadata,
} from "./workspaceShell.types";

interface ReviewedSources {
  reviewId?: string | null;
  items: ReviewSource[];
}

export interface SourceReviewState {
  runBlockedReason?: string;
  chatEmptyMessage?: string;
  chatFrozenReason?: string;
}

// Their `= null` defaults read as the type `null` from here.
const useDesignReviewController =
  useDesignReviewControllerJs as unknown as (options: {
    envId: string;
    sources: ReviewedSources | null;
    jobSourceReview?: JobSourceReview | null;
    jobStage?: string;
    enabled: boolean;
    onSourceSettled: () => void;
  }) => ReturnType<typeof useDesignReviewControllerJs>;
const resolveSourceReviewState =
  resolveSourceReviewStateJs as unknown as (options: {
    sourceReview?: object;
    sourceLoadFailed: boolean;
    jobSourceReview?: JobSourceReview | null;
    jobStage?: string;
    panelState: { reviewId?: string } | null;
  }) => SourceReviewState;

interface SourceReviewStageOptions {
  envId: string;
  env: WorkspaceEnv | null;
  metadata: WorkspaceJobMetadata;
  jobStage?: string;
}

const isOneOf = (value: string | null | undefined, options: string[]) =>
  value != null && options.includes(value);

/**
 * Which review the environment waits on: a source review on its own page, the
 * design review with its sources, or neither. Follows the source review, so the
 * job and the environment list refresh when it settles.
 */
export default function useSourceReviewStage({
  envId,
  env,
  metadata,
  jobStage,
}: SourceReviewStageOptions) {
  const design = designOf(metadata);
  const reviewId = metadata.source_review?.id || metadata.source_review_id;
  // A design reports awaiting_approval for its source review and for its proposal; the review
  // is the one while its source review is still open.
  const reviewOpen =
    Boolean(reviewId) &&
    !isOneOf(metadata.source_review?.state, [
      "accepted",
      "cancelled",
      "expired",
    ]);
  const designReviewStatus = metadata.design_review?.status;
  const reviewSources = metadata.review_sources || [];
  const sourcedReview =
    Boolean(reviewId) &&
    reviewSources.length > 0 &&
    !design &&
    (isOneOf(designReviewStatus, ["reading", "awaiting_approval"]) ||
      (designReviewStatus === "approved" &&
        isOneOf(jobStage, SOURCE_REVIEW_STAGES)));
  const approvedSources = sourcedReview && designReviewStatus === "approved";
  const {
    data: approvedSourceReview,
    isError: approvedSourceError,
    errorUpdateCount: approvedSourceErrorCount,
  } = useEnvironmentSourceReview(approvedSources ? reviewId : null);
  const addingSources =
    approvedSources &&
    !approvedSourceError &&
    (approvedSourceReview
      ? ["accepting", "accepted"].includes(approvedSourceReview.state) ||
        (approvedSourceReview.state === "ready" &&
          !approvedSourceReview.acceptance_error)
      : approvedSourceErrorCount === 0);
  const sourcedReady =
    sourcedReview && designReviewStatus !== "reading" && !addingSources;
  const reviewStage =
    !sourcedReview &&
    (isOneOf(jobStage, SOURCE_REVIEW_STAGES) ||
      (jobStage === DESIGN_STATE.AWAITING_APPROVAL && reviewOpen));
  const queryClient = useQueryClient();
  const refreshAfterSourceSettle = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) });
    queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
  }, [queryClient, envId]);
  const approvedSourceStateRef = useRef(approvedSourceReview?.state);
  useEffect(() => {
    const nextState = approvedSourceReview?.state;
    const prevState = approvedSourceStateRef.current;
    approvedSourceStateRef.current = nextState;
    if (
      approvedSources &&
      prevState &&
      nextState &&
      nextState !== prevState &&
      (prevState === "accepting" ||
        ["accepted", "cancelled", "expired"].includes(nextState))
    ) {
      refreshAfterSourceSettle();
      queryClient.invalidateQueries({ queryKey: designReviewKey(envId) });
    }
  }, [
    approvedSources,
    approvedSourceReview?.state,
    refreshAfterSourceSettle,
    queryClient,
    envId,
  ]);
  const plainDesignReview =
    Boolean(env?.awaitingApproval) && !design && !reviewStage && !addingSources;
  const designReviewShown = plainDesignReview || sourcedReady;
  const designReviewVisible =
    Boolean(env) &&
    !metadata.customization &&
    metadata.adaptation?.mode !== "run" &&
    !(
      metadata.adaptation?.mode === "review" &&
      !metadata.adaptation_result?.composition_id
    ) &&
    designReviewShown;
  const designReviewSources: ReviewedSources | null = sourcedReady
    ? { reviewId, items: reviewSources }
    : null;
  const designReview = useDesignReviewController({
    envId,
    sources: designReviewSources,
    jobSourceReview: metadata.source_review,
    jobStage,
    enabled: designReviewVisible,
    onSourceSettled: refreshAfterSourceSettle,
  });
  const standaloneReviewActive = Boolean(reviewStage && reviewId);
  const standaloneSourceQuery = useEnvironmentSourceReview(
    standaloneReviewActive ? reviewId : null,
  );
  const standaloneSourceStateRef = useRef(standaloneSourceQuery.data?.state);
  useEffect(() => {
    const nextState = standaloneSourceQuery.data?.state;
    const prevState = standaloneSourceStateRef.current;
    standaloneSourceStateRef.current = nextState;
    if (
      standaloneReviewActive &&
      prevState &&
      nextState &&
      nextState !== prevState &&
      (["reading", "accepting"].includes(prevState) ||
        ["cancelled", "expired"].includes(nextState))
    ) {
      refreshAfterSourceSettle();
    }
  }, [
    standaloneReviewActive,
    standaloneSourceQuery.data?.state,
    refreshAfterSourceSettle,
  ]);
  const [standalonePanelState, setStandalonePanelState] = useState<{
    reviewId?: string;
  } | null>(null);
  const standalonePanel =
    standalonePanelState?.reviewId === reviewId ? standalonePanelState : null;
  const standaloneSourceState = standaloneReviewActive
    ? resolveSourceReviewState({
        sourceReview: standaloneSourceQuery.data,
        sourceLoadFailed: standaloneSourceQuery.isError,
        jobSourceReview: metadata.source_review,
        jobStage,
        panelState: standalonePanel,
      })
    : null;

  return {
    reviewId,
    reviewSources,
    designReviewStatus,
    sourcedReview,
    addingSources,
    addingApprovedSources:
      addingSources && approvedSourceReview?.state !== "accepted",
    reviewStage,
    refreshAfterSourceSettle,
    designReviewShown,
    designReviewSources,
    designReview,
    standaloneSourceState,
    onStandalonePanelState: setStandalonePanelState,
  };
}

export type SourceReviewStage = ReturnType<typeof useSourceReviewStage>;
