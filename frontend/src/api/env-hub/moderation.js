import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { HARNESS_CATALOGUE_KEY } from "src/api/harness/releases";
import { envHubKeys } from "./keys";

export const ENV_HUB_REVIEW_STATUS = Object.freeze({
  NONE: "none",
  PENDING: "pending",
  APPROVED: "approved",
  REJECTED: "rejected",
});

export const ENV_HUB_REVIEW_DECISION = Object.freeze({
  APPROVE: "approve",
  REJECT: "reject",
});

export const ENV_HUB_COMMUNITY_MODERATION_ACTION = Object.freeze({
  QUARANTINE: "quarantine",
  REMOVE: "remove",
  RESTORE: "restore",
  REPORT: "report",
});

export const ENV_HUB_ENTRY_STATUS = Object.freeze({
  LISTED: "listed",
  UNLISTED: "unlisted",
  QUARANTINED: "quarantined",
  REMOVED: "removed",
});

export const ENV_HUB_ANSWER_EXPOSURE = Object.freeze({
  WITHHELD: "withheld",
  PUBLIC_UPSTREAM: "public_upstream",
});

export const ENV_HUB_MODERATION_CATEGORY = Object.freeze({
  SECURITY_ISSUE: "security issue",
  LICENCE_ISSUE: "licence issue",
  BREAKS_HUB_RULES: "breaks Hub rules",
  PUBLISHER_REQUEST: "publisher's request",
});

export const ENV_HUB_MODERATION_CATEGORY_OPTIONS = Object.freeze([
  Object.freeze({
    value: ENV_HUB_MODERATION_CATEGORY.SECURITY_ISSUE,
    label: "Security issue",
  }),
  Object.freeze({
    value: ENV_HUB_MODERATION_CATEGORY.LICENCE_ISSUE,
    label: "Licence issue",
  }),
  Object.freeze({
    value: ENV_HUB_MODERATION_CATEGORY.BREAKS_HUB_RULES,
    label: "Breaks Hub rules",
  }),
  Object.freeze({
    value: ENV_HUB_MODERATION_CATEGORY.PUBLISHER_REQUEST,
    label: "Publisher's request",
  }),
]);

export const normalizeEnvHubHandle = (handle) =>
  typeof handle === "string" && handle.startsWith("@")
    ? handle.slice(1)
    : String(handle || "");

export const reviewEnvHubSubmission = async ({
  submissionId,
  decision,
  note = "",
}) => {
  const trimmedNote = typeof note === "string" ? note.trim() : "";
  return (
    await axios.post(
      apiPath("/simulate/api/hub/submissions/{submission_id}/review/", {
        submission_id: submissionId,
      }),
      {
        decision,
        note: trimmedNote,
      },
    )
  ).data;
};

export const moderateEnvHubCommunityEntry = async ({
  handle,
  name,
  action,
  category = "",
  note = "",
}) => {
  const payload = { action };
  const trimmedCategory = typeof category === "string" ? category.trim() : "";
  const trimmedNote = typeof note === "string" ? note.trim() : "";
  if (trimmedCategory) payload.category = trimmedCategory;
  if (trimmedNote) payload.note = trimmedNote;
  return (
    await axios.post(
      apiPath("/simulate/api/hub/environments/{handle}/{name}/moderate/", {
        handle: normalizeEnvHubHandle(handle),
        name,
      }),
      payload,
    )
  ).data;
};

export const reportEnvHubEntry = async ({
  handle,
  name,
  category,
  note = "",
}) =>
  moderateEnvHubCommunityEntry({
    handle,
    name,
    action: ENV_HUB_COMMUNITY_MODERATION_ACTION.REPORT,
    category,
    note,
  });

const invalidateModerationQueries = (queryClient) => {
  queryClient.invalidateQueries({ queryKey: envHubKeys.submissions() });
  queryClient.invalidateQueries({ queryKey: envHubKeys.registry() });
  queryClient.invalidateQueries({ queryKey: HARNESS_CATALOGUE_KEY });
};

export function useReviewEnvHubSubmission() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: reviewEnvHubSubmission,
    onSuccess: () => invalidateModerationQueries(queryClient),
    meta: { errorHandled: true },
  });
}

export function useModerateEnvHubEntry() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: moderateEnvHubCommunityEntry,
    onSuccess: () => invalidateModerationQueries(queryClient),
    meta: { errorHandled: true },
  });
}

export function useReportEnvHubEntry() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: reportEnvHubEntry,
    onSuccess: () => invalidateModerationQueries(queryClient),
    meta: { errorHandled: true },
  });
}
