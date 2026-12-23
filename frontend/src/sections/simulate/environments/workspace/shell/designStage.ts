import { designProgress } from "src/pages/dashboard/harness/harnessShared";
import type {
  HarnessConversationBlockingInputApi,
  HarnessConversationReadApi,
} from "src/generated/api-contracts/api.schemas";
import { DESIGN_STATE } from "../../myEnvironments.constants";
import {
  designApproved,
  designQuestion,
  typeQuestion,
} from "../../design/designQuestion";
import type { WorkspaceDesign } from "./workspaceShell.types";

interface DesignStageInput {
  // The job's design; null for a build that isn't one.
  design: WorkspaceDesign | null;
  conversation?: HarnessConversationReadApi;
  stage?: string;
  building: boolean;
  reviewStage: boolean;
}

/** Where a design is: asking, being drafted, or approved and building. */
export function designStageOf({
  design,
  conversation,
  stage,
  building,
  reviewStage,
}: DesignStageInput) {
  // The backend's own design state, when it sends one, wins over the conversation.
  const designState =
    Object.values(DESIGN_STATE).find((state) => state === stage) ?? null;
  const question: HarnessConversationBlockingInputApi | null =
    design && designQuestion(conversation);
  const typeAsk: HarnessConversationBlockingInputApi | null =
    design && typeQuestion(conversation);
  const awaiting = designState
    ? designState === DESIGN_STATE.AWAITING_APPROVAL
    : Boolean(question);
  // The builder drafts the design before it asks for approval; nothing is
  // built until the person approves it, so this is not a build yet. A resumed
  // design may already be approved in its checkpoint, so it keeps the build view.
  // Waiting with no proposal to show yet still reads as the design page.
  const drafting = designState
    ? building && !question && !reviewStage
    : design !== null &&
      !design.resume_from &&
      building &&
      !reviewStage &&
      !question &&
      !designApproved(conversation) &&
      !designProgress(conversation).has("approved");
  // Once approved, a design builds like any other build: the strip above the tabs.
  const designBuilds =
    Boolean(design) && building && !question && !drafting && !reviewStage;

  return { designState, question, typeAsk, awaiting, drafting, designBuilds };
}

export type DesignStage = ReturnType<typeof designStageOf>;
