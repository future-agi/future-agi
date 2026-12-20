import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import type {
  HarnessQualityReviewActorApi,
  HarnessQualityReviewCountsApi,
  HarnessScenarioQualityReviewApi,
  HarnessScenarioQualityReviewResultApi,
} from "src/generated/api-contracts/api.schemas";
import { harnessScenariosListKey } from "./scenariosHooks";

export const QUALITY_REVIEW_STATUS = {
  UNREVIEWED: "unreviewed",
  LOOKS_GOOD: "looks_good",
  FLAGGED: "flagged",
  SET_ASIDE: "set_aside",
} as const;

export type QualityReviewStatus =
  (typeof QUALITY_REVIEW_STATUS)[keyof typeof QUALITY_REVIEW_STATUS];

export const QUALITY_GATE_STATE = {
  NEEDS_WORK: "needs_work",
  SPOT_CHECK: "spot_check",
  READY: "ready",
} as const;

export type QualityGateState =
  (typeof QUALITY_GATE_STATE)[keyof typeof QUALITY_GATE_STATE];

export const QUALITY_REVIEW_NOTE_MAX_LENGTH = 500;
export const QUALITY_REVIEW_SAMPLE_TARGET = 10;

export const QUALITY_REVIEW_STATUS_META: Record<
  QualityReviewStatus,
  { label: string; icon: string; tone: string }
> = {
  [QUALITY_REVIEW_STATUS.UNREVIEWED]: {
    label: "Unreviewed",
    icon: "solar:clock-circle-linear",
    tone: "text.secondary",
  },
  [QUALITY_REVIEW_STATUS.LOOKS_GOOD]: {
    label: "Looks good",
    icon: "solar:check-circle-linear",
    tone: "status.success.fg",
  },
  [QUALITY_REVIEW_STATUS.FLAGGED]: {
    label: "Flagged",
    icon: "solar:flag-linear",
    tone: "status.warning.fg",
  },
  [QUALITY_REVIEW_STATUS.SET_ASIDE]: {
    label: "Set aside",
    icon: "solar:shield-warning-linear",
    tone: "status.danger.fg",
  },
};

export const QUALITY_REVIEW_BADGE_MAP: Partial<
  Record<
    QualityReviewStatus,
    { role: "success" | "warning" | "danger"; label: string }
  >
> = {
  [QUALITY_REVIEW_STATUS.LOOKS_GOOD]: { role: "success", label: "Looks good" },
  [QUALITY_REVIEW_STATUS.FLAGGED]: { role: "warning", label: "Flagged" },
  [QUALITY_REVIEW_STATUS.SET_ASIDE]: { role: "danger", label: "Set aside" },
};

export const QUALITY_GATE_BADGE_MAP: Record<
  QualityGateState,
  { role: "danger" | "warning" | "success"; label: string }
> = {
  [QUALITY_GATE_STATE.NEEDS_WORK]: { role: "danger", label: "Needs work" },
  [QUALITY_GATE_STATE.SPOT_CHECK]: { role: "warning", label: "In progress" },
  [QUALITY_GATE_STATE.READY]: { role: "success", label: "Ready" },
};

export type QualityReviewActor = HarnessQualityReviewActorApi;

export type ScenarioQualityReview = Omit<
  HarnessScenarioQualityReviewApi,
  "reviewed_by" | "reviewed_at"
> & {
  reviewed_by: QualityReviewActor | null;
  reviewed_at: string | null;
};

export type ScenarioQualityReviewItemResponse = Omit<
  HarnessScenarioQualityReviewResultApi,
  "quality_review"
> & {
  quality_review: ScenarioQualityReview;
};

export type QualityReviewCounts = HarnessQualityReviewCountsApi;

export interface QualityReviewSummary {
  readonly totalCount: number;
  readonly reviewedCount: number;
  readonly sampleCount: number;
  readonly flaggedCount: number;
  readonly setAsideCount: number;
  readonly staleCount: number;
}

export interface SetScenarioQualityReviewInput {
  scenarioKey: string;
  status: QualityReviewStatus;
  note?: string;
}

export function buildQualityReviewSummary({
  counts,
  items = [],
  totalScenarioCount,
}: {
  counts?: QualityReviewCounts | null;
  items?: ReadonlyArray<{ qualityReview?: ScenarioQualityReview | null }>;
  totalScenarioCount?: number;
}): QualityReviewSummary {
  if (counts) {
    const totalCount = counts.total;
    const reviewedCount =
      counts.looks_good + counts.flagged + counts.set_aside;
    return {
      totalCount,
      reviewedCount,
      sampleCount: Math.min(QUALITY_REVIEW_SAMPLE_TARGET, totalCount),
      flaggedCount: counts.flagged,
      setAsideCount: counts.set_aside,
      staleCount: counts.stale,
    };
  }
  const totalCount = totalScenarioCount ?? items.length;
  const reviewedCount = items.filter(
    (item) =>
      item.qualityReview &&
      item.qualityReview.status !== QUALITY_REVIEW_STATUS.UNREVIEWED,
  ).length;
  const flaggedCount = items.filter(
    (item) => item.qualityReview?.status === QUALITY_REVIEW_STATUS.FLAGGED,
  ).length;
  const setAsideCount = items.filter(
    (item) => item.qualityReview?.status === QUALITY_REVIEW_STATUS.SET_ASIDE,
  ).length;
  const staleCount = items.filter((item) =>
    Boolean(item.qualityReview?.stale),
  ).length;
  return {
    totalCount,
    reviewedCount,
    sampleCount: Math.min(QUALITY_REVIEW_SAMPLE_TARGET, totalCount),
    flaggedCount,
    setAsideCount,
    staleCount,
  };
}

export function resolveQualityGateState(
  summary: QualityReviewSummary,
): QualityGateState {
  if (
    summary.setAsideCount > 0 ||
    summary.flaggedCount > 0 ||
    summary.staleCount > 0
  ) {
    return QUALITY_GATE_STATE.NEEDS_WORK;
  }
  if (summary.reviewedCount < summary.sampleCount) {
    return QUALITY_GATE_STATE.SPOT_CHECK;
  }
  return QUALITY_GATE_STATE.READY;
}

const singleQualityReviewPath = (
  environmentId: string,
  scenarioKey: string,
): string =>
  apiPath(
    "/simulate/api/harness-environments/{environment_id}/scenarios/{scenario_key}/quality-review/",
    {
      environment_id: environmentId,
      scenario_key: scenarioKey,
    },
  );

function validateNoteLength(note: string | undefined): string | undefined {
  if (note === undefined) return undefined;
  if (note.length > QUALITY_REVIEW_NOTE_MAX_LENGTH) {
    throw new Error(
      "Quality review note must be at most " +
        String(QUALITY_REVIEW_NOTE_MAX_LENGTH) +
        " characters.",
    );
  }
  return note;
}

export async function setScenarioQualityReview(
  environmentId: string,
  input: SetScenarioQualityReviewInput,
): Promise<ScenarioQualityReviewItemResponse> {
  const validatedNote = validateNoteLength(input.note);
  const body: { status: QualityReviewStatus; note?: string } = {
    status: input.status,
  };
  if (validatedNote !== undefined) {
    body.note = validatedNote;
  }

  const response = await axios.put<ScenarioQualityReviewItemResponse>(
    singleQualityReviewPath(environmentId, input.scenarioKey),
    body,
  );
  return response.data;
}

export function useSetScenarioQualityReview(environmentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (input: SetScenarioQualityReviewInput) =>
      setScenarioQualityReview(environmentId, input),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: harnessScenariosListKey(environmentId),
      }),
  });
}
