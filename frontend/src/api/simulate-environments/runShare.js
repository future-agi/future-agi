import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";
import { isTerminalLiveRunStatus } from "./liveRun.constants";

export const RUN_SHARE_ERROR_CODE = Object.freeze({
  NOT_FOUND: "not_found",
  CONFLICT: "conflict",
  LIVE_VIEW_DISABLED: "live_view_disabled",
});

export const RUN_SHARE_EXPIRY_DAYS = Object.freeze({
  NEVER: null,
  SEVEN_DAYS: 7,
  THIRTY_DAYS: 30,
  NINETY_DAYS: 90,
});

export const SHARED_RUN_PUBLIC_PATH_PREFIX = "/shared-runs";

const UNAUTHENTICATED_HEADERS = Object.freeze({
  Authorization: null,
  "X-Organization-Id": null,
  "X-Workspace-Id": null,
});

export const runSharePath = (executionId) =>
  apiPath("/simulate/v3/test-executions/{test_execution_id}/share/", {
    test_execution_id: executionId,
  });

export const sharedRunReportPath = (token) =>
  apiPath("/simulate/v3/shared-runs/{token}/", {
    token,
  });

export const runShareKey = (executionId) => [
  "simulation-run-share",
  executionId,
];

export const sharedRunReportKey = (token) => [
  "simulation-shared-run-report",
  token,
];

export function isRunShareable(status) {
  return isTerminalLiveRunStatus(status);
}

export function resolveRunShareUrl(share) {
  const rawUrl = typeof share?.url === "string" ? share.url.trim() : "";
  if (rawUrl) {
    if (/^https?:\/\//i.test(rawUrl)) {
      return rawUrl;
    }
    if (rawUrl.startsWith("/") && !rawUrl.startsWith("//")) {
      const origin =
        typeof window !== "undefined" ? window.location.origin : "";
      return `${origin}${rawUrl}`;
    }
  }
  const token = typeof share?.token === "string" ? share.token.trim() : "";
  if (!token) return null;
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  return `${origin}${SHARED_RUN_PUBLIC_PATH_PREFIX}/${encodeURIComponent(token)}`;
}

export async function fetchRunShare(executionId) {
  try {
    const response = await axios.get(runSharePath(executionId));
    return response.data ?? null;
  } catch (error) {
    const status = error?.statusCode ?? error?.response?.status;
    if (
      status === 404 &&
      error?.code !== RUN_SHARE_ERROR_CODE.LIVE_VIEW_DISABLED
    ) {
      return null;
    }
    throw error;
  }
}

export async function createRunShare(
  executionId,
  { expiresInDays = RUN_SHARE_EXPIRY_DAYS.NEVER } = {},
) {
  const payload = {
    expires_in_days:
      expiresInDays === null || expiresInDays === undefined
        ? null
        : Number(expiresInDays),
  };
  const response = await axios.post(runSharePath(executionId), payload);
  return response.data;
}

export async function revokeRunShare(executionId) {
  await axios.delete(runSharePath(executionId));
  return null;
}

export async function fetchSharedRunReport(token) {
  const response = await axios.get(sharedRunReportPath(token), {
    headers: { ...UNAUTHENTICATED_HEADERS },
  });
  return response.data;
}

export function useRunShare(executionId, { enabled = true } = {}) {
  const query = useQuery({
    queryKey: runShareKey(executionId),
    queryFn: () => fetchRunShare(executionId),
    enabled: Boolean(executionId) && Boolean(enabled),
    retry: false,
    staleTime: 30_000,
    meta: { errorHandled: true },
  });

  return {
    ...query,
    share: query.data ?? null,
  };
}

export function useCreateRunShare(executionId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      executionId: overrideId,
      expiresInDays = RUN_SHARE_EXPIRY_DAYS.NEVER,
    } = {}) => createRunShare(overrideId ?? executionId, { expiresInDays }),
    meta: { errorHandled: true },
    onSuccess: (share, variables) => {
      const targetId = variables?.executionId ?? executionId;
      if (!targetId) return;
      queryClient.setQueryData(runShareKey(targetId), share ?? null);
    },
  });
}

export function useRevokeRunShare(executionId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ executionId: overrideId } = {}) =>
      revokeRunShare(overrideId ?? executionId),
    meta: { errorHandled: true },
    onSuccess: (_, variables) => {
      const targetId = variables?.executionId ?? executionId;
      if (!targetId) return;
      queryClient.setQueryData(runShareKey(targetId), null);
      queryClient.invalidateQueries({ queryKey: runShareKey(targetId) });
      queryClient.removeQueries({ queryKey: ["simulation-shared-run-report"] });
    },
  });
}

export function useSharedRunReport(token, { enabled = true } = {}) {
  const normalizedToken = typeof token === "string" ? token.trim() : "";
  const query = useQuery({
    queryKey: sharedRunReportKey(normalizedToken),
    queryFn: () => fetchSharedRunReport(normalizedToken),
    enabled: Boolean(normalizedToken) && Boolean(enabled),
    retry: false,
    staleTime: 60_000,
    meta: { errorHandled: true },
  });

  return {
    ...query,
    report: query.data ?? null,
  };
}
