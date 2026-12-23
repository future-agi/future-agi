import { useEffect } from "react";
import { useQueryClient } from "@tanstack/react-query";

import {
  designOf,
  harnessEnvironmentKey,
} from "src/api/simulate-environments/environment";
import {
  useEnvironmentVersions,
  useNudges,
} from "src/api/simulate-environments/versions";
import { CONSOLE_COPY } from "../../buildEnvironment/build.constants";
import {
  atLeastResumePoint,
  buildStartTime,
  designBuildStep,
  designStartTime,
  landedOf,
  stepOfStage,
  stopSentence,
  stoppedStep,
  stoppingStep,
  tabWaits as tabWaitsJs,
} from "../buildSteps";
import type {
  BuildStep,
  TabWaits,
  WorkspaceDesign,
  WorkspaceEnv,
  WorkspaceJob,
  WorkspaceJobMetadata,
} from "./workspaceShell.types";

// Its `reason = null` default reads as the type `null` from here.
const tabWaits = tabWaitsJs as unknown as (
  step: BuildStep,
  options: {
    stopped?: boolean;
    reason?: string | null;
    landed: ReturnType<typeof landedOf>;
  },
) => TabWaits;

interface BuildStepsOptions {
  env: WorkspaceEnv | null;
  backed: boolean;
  job?: WorkspaceJob;
  building: boolean;
  buildPausedOrFailed: boolean;
}

/**
 * The step a build is on, or stopped at, and what each tab waits for because of
 * it. The environment detail is read again each time the step moves.
 */
export default function useBuildSteps(
  envId: string,
  { env, backed, job, building, buildPausedOrFailed }: BuildStepsOptions,
) {
  const queryClient = useQueryClient();
  const metadata: WorkspaceJobMetadata = job?.job?.metadata || {};
  const design: WorkspaceDesign | null = designOf(metadata);
  const jobStatus = job?.status;
  const buildStage = jobStatus?.stage;
  const jobEvents = job?.events;
  const readsAgent = !design && !env?.designApproved;
  const stopping = building && Boolean(jobStatus?.cancel_requested_at);
  // A design build reports no job stages; it advances by its own design steps.
  const liveStep: BuildStep | null =
    design && building
      ? designBuildStep(job?.conversation, {
          resumed: Boolean(design.resume_from),
        })
      : stopping
        ? stoppingStep({
            events: jobEvents,
            outputs: job?.stage_outputs,
            designApproved: Boolean(env?.designApproved),
          })
        : building
          ? atLeastResumePoint(
              stepOfStage(buildStage, { readsAgent }),
              jobStatus,
            )
          : null;
  const stopStep: BuildStep | null = buildPausedOrFailed
    ? stoppedStep(jobStatus, {
        events: jobEvents,
        outputs: job?.stage_outputs,
        designApproved: Boolean(env?.designApproved),
        metadata,
      })
    : null;
  const stoppedCopy = stopStep?.held
    ? CONSOLE_COPY.stoppedUnstarted
    : CONSOLE_COPY.stopped;
  const buildVersions = useEnvironmentVersions(envId, {
    enabled: backed && building && Boolean(env?.versioning?.enabled),
  });
  const stoppedNudges = useNudges(envId, {
    enabled:
      backed && Boolean(stopStep) && Boolean(env?.versioning?.nudges_enabled),
  });
  const pendingOffer = stoppedNudges.data?.pendingEnvironment;
  const newerOffer = pendingOffer?.facts?.firstBuild ? pendingOffer : null;
  const landed = landedOf(env, liveStep || stopStep, {
    versions:
      Boolean(stopStep) ||
      Boolean(buildVersions.data && !buildVersions.data.empty),
  });
  const waitsByTab: TabWaits = liveStep
    ? tabWaits(liveStep, { landed })
    : stopStep
      ? tabWaits(stopStep, {
          stopped: true,
          reason: stopSentence(jobStatus, stopStep),
          landed,
        })
      : {};
  const buildStartedAt: string | null | undefined = design
    ? (design.resume_from &&
        jobStatus?.stage !== "queued" &&
        jobStatus?.attempt_started_at) ||
      designStartTime(job?.conversation)
    : buildStartTime(jobStatus, {
        events: jobEvents,
        approvedAt: env?.designApproved
          ? job?.job?.metadata?.design_review?.approved_at
          : null,
      });
  const liveStepNo = liveStep?.no;
  useEffect(() => {
    if (building && (buildStage || liveStepNo))
      queryClient.invalidateQueries({
        queryKey: harnessEnvironmentKey(envId),
      });
  }, [building, buildStage, liveStepNo, envId, queryClient]);

  return {
    buildStage,
    readsAgent,
    stopping,
    liveStep,
    stopStep,
    stoppedCopy,
    newerOffer,
    waitsByTab,
    buildStartedAt,
  };
}

export type BuildSteps = ReturnType<typeof useBuildSteps>;
