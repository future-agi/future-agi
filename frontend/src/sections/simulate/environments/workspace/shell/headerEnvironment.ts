import { designOf } from "src/api/simulate-environments/environment";
import { withReviewHeaderStatus } from "../designReview/designReview.utils";
import { waitingCapacityTooltip } from "../runs/runs.constants";
import {
  DESIGN_STATE,
  ENV_STATUS,
  STATUS_META,
} from "../../myEnvironments.constants";
import { WORKSPACE_COPY } from "../workspace.constants";
import type { DesignStage } from "./designStage";
import type { SourceReviewStage } from "./useSourceReviewStage";
import type { WorkspaceEnv, WorkspaceJob } from "./workspaceShell.types";

interface DesignBuildHeaderInput {
  env: WorkspaceEnv;
  // The name from the environment detail or the job; the job poll's own when neither has one.
  name?: string;
  isDesign: boolean;
  stage: DesignStage;
  review: SourceReviewStage;
  buildFailed: boolean;
}

/** What the header names before a design builds: the review or approval it waits on, and why Run is off. */
export function designBuildHeader({
  env,
  name,
  isDesign,
  stage: { designState, question, awaiting, drafting },
  review: { reviewId, reviewStage, standaloneSourceState },
  buildFailed,
}: DesignBuildHeaderInput): {
  env: WorkspaceEnv;
  runBlockedReason?: string;
} {
  const buildingEnv = {
    ...env,
    name: name || env.name,
    // Until the design is approved nothing is built, so Cancel names the design.
    beforeDesignApproval:
      isDesign && (reviewStage || Boolean(question) || drafting),
  };
  if (standaloneSourceState) {
    return {
      env: withReviewHeaderStatus(buildingEnv, standaloneSourceState),
      runBlockedReason: standaloneSourceState.runBlockedReason,
    };
  }
  const runBlockedReason = buildFailed
    ? WORKSPACE_COPY.failedTooltip
    : WORKSPACE_COPY.buildingTooltip;
  if (awaiting) {
    return {
      env: {
        ...buildingEnv,
        buildingLabel: "Awaiting approval",
        buildingTooltip: "Review and approve to continue.",
        awaitingApproval: true,
      },
      runBlockedReason,
    };
  }
  if (
    reviewStage &&
    !reviewId &&
    (buildingEnv.status === ENV_STATUS.AWAITING_APPROVAL ||
      buildingEnv.awaitingApproval)
  ) {
    return {
      env: {
        ...buildingEnv,
        status: ENV_STATUS.BUILDING,
        awaitingApproval: false,
        buildingLabel: WORKSPACE_COPY.buildingLabel,
        buildingTooltip: WORKSPACE_COPY.buildingTooltip,
      },
      runBlockedReason,
    };
  }
  // The pill says Designing only when the backend says so; until then it reads Building.
  if (designState === DESIGN_STATE.DESIGNING) {
    return {
      env: {
        ...buildingEnv,
        buildingLabel: STATUS_META.designing.label,
        buildingTooltip: WORKSPACE_COPY.designingTooltip,
      },
      runBlockedReason,
    };
  }
  return { env: buildingEnv, runBlockedReason };
}

interface LiveOverlays {
  job?: WorkspaceJob;
  // The environment detail's name.
  backedName?: string;
  composition: unknown;
  building: boolean;
  stopping: boolean;
  addingSources: boolean;
  addingApprovedSources: boolean;
  designBuilds: boolean;
}

/** The environment as the live workspace shows it: `env` itself when nothing overlays it. */
export function liveEnvironment<Env extends object>(
  env: Env,
  {
    job,
    backedName,
    composition,
    building,
    stopping,
    addingSources,
    addingApprovedSources,
    designBuilds,
  }: LiveOverlays,
) {
  const metadata = job?.job?.metadata;
  const capacityQueue = job?.status?.capacity_queue;
  const waitingForCapacity =
    building && !stopping && capacityQueue?.state === "waiting_for_capacity";
  const isDesign = Boolean(designOf(metadata));
  // A rename writes the fresh detail back into the detail cache, but `env` here
  // is derived from the job poll (name from job metadata), so it would keep the
  // old name in the header. Overlay the detail's name for a backed env so a
  // rename shows everywhere the moment it lands, not only in the Settings field.
  if (
    !backedName &&
    !composition &&
    !isDesign &&
    !addingSources &&
    !waitingForCapacity
  )
    return env;
  return {
    ...env,
    ...(backedName ? { name: backedName } : {}),
    ...(composition ? { composition } : {}),
    ...(waitingForCapacity
      ? {
          status: ENV_STATUS.WAITING_FOR_CAPACITY,
          statusLabel: STATUS_META.waiting_for_capacity.label,
          statusTooltip: waitingCapacityTooltip(capacityQueue?.reason),
        }
      : {}),
    ...(addingSources
      ? {
          status: addingApprovedSources
            ? ENV_STATUS.ADDING_SOURCES
            : ENV_STATUS.BUILDING,
          awaitingApproval: false,
          statusTooltip: addingApprovedSources
            ? WORKSPACE_COPY.addingSourcesTooltip
            : WORKSPACE_COPY.buildingTooltip,
        }
      : {}),
    // Built by the builder from a design: it has no agent of its own.
    // Its suite, once built, is what an agent is fitted and adapted to.
    ...(isDesign && !designBuilds
      ? {
          fromDesign: true,
          suiteId: metadata?.design_result?.suite?.id || null,
        }
      : {}),
  };
}
