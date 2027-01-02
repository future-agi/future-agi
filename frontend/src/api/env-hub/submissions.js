import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { envHubKeys } from "./keys";

export const ENV_HUB_CERTIFICATION_STATUS = Object.freeze({
  NONE: "none",
  PENDING: "pending",
  CERTIFYING: "certifying",
  CERTIFIED: "certified",
  REJECTED: "rejected",
});

export const ENV_HUB_CHECK_GROUP = Object.freeze({
  STATIC: "static",
  CERTIFICATION: "certification",
});

export const ENV_HUB_CHECK_STATUS = Object.freeze({
  WAITING: "waiting",
  PASSED: "passed",
  FAILED: "failed",
  NOT_CHECKED: "not_checked",
});

export const UNMEASURED_SAMPLE_LABEL = "not measured";
export const SUBMISSION_POLL_INTERVAL_MS = 3000;

const POLLING_STATUSES = new Set([
  ENV_HUB_CERTIFICATION_STATUS.PENDING,
  ENV_HUB_CERTIFICATION_STATUS.CERTIFYING,
]);

export const httpStatusCode = (error) => {
  if (typeof error?.statusCode === "number") return error.statusCode;
  if (typeof error?.response?.status === "number") return error.response.status;
  return null;
};

export const isSubmissionInFlight = (submission) =>
  Boolean(
    submission && POLLING_STATUSES.has(submission.certification_status),
  );

export function formatSampleSize(checked, total, notCheckedCount = null) {
  const hasMeasuredSample =
    typeof checked === "number" && typeof total === "number" && total > 0;
  const baseLabel = hasMeasuredSample
    ? `${checked.toLocaleString()} of ${total.toLocaleString()} ${total === 1 ? "task" : "tasks"} checked`
    : UNMEASURED_SAMPLE_LABEL;

  if (typeof notCheckedCount === "number" && notCheckedCount > 0) {
    return `${baseLabel} · ${notCheckedCount.toLocaleString()} not checked`;
  }
  return baseLabel;
}

export const getEnvHubSubmission = async (submissionId) =>
  (
    await axios.get(
      apiPath("/simulate/api/hub/submissions/{submission_id}/", {
        submission_id: submissionId,
      }),
    )
  ).data;

export function useEnvHubSubmission(
  submissionId,
  { enabled = true, pollIntervalMs = SUBMISSION_POLL_INTERVAL_MS } = {},
) {
  return useQuery({
    queryKey: envHubKeys.submission(submissionId),
    queryFn: () => getEnvHubSubmission(submissionId),
    enabled: Boolean(submissionId) && enabled,
    retry: false,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      const { data, error } = query.state;
      if (error) return false;
      if (!data || data.features?.private_registry !== true) return false;
      return isSubmissionInFlight(data) ? pollIntervalMs : false;
    },
    meta: { errorHandled: true },
  });
}
