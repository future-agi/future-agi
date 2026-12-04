import {
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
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

export const RUN_SHARE_MUTATION_ACTION = Object.freeze({
  CREATE: "create",
  REVOKE: "revoke",
});

export const SHARED_RUN_PUBLIC_PATH_PREFIX = "/shared-runs";

const UNAUTHENTICATED_HEADERS = Object.freeze({
  Authorization: null,
  "X-Organization-Id": null,
  "X-Workspace-Id": null,
});

// Per-execution mutation epoch, active count, reconciliation flag, and FIFO
// queue so stale GETs cannot overwrite newer tokens and overlapping
// create/replace/revoke mutations across dialog close/reopen/remount never
// race out of order on the wire.
const shareMutationStateByExecution = new Map();

function getShareMutationState(executionId) {
  if (!executionId) {
    return {
      epoch: 0,
      activeMutations: 0,
      needsReconcile: false,
      queue: Promise.resolve(),
    };
  }
  let state = shareMutationStateByExecution.get(executionId);
  if (!state) {
    state = {
      epoch: 0,
      activeMutations: 0,
      needsReconcile: false,
      queue: Promise.resolve(),
    };
    shareMutationStateByExecution.set(executionId, state);
  }
  return state;
}

function getShareEpoch(executionId) {
  return getShareMutationState(executionId).epoch;
}

export function hasActiveShareMutation(executionId) {
  return getShareMutationState(executionId).activeMutations > 0;
}

function beginShareMutation(executionId) {
  const state = getShareMutationState(executionId);
  state.epoch += 1;
  state.activeMutations += 1;
  return state.epoch;
}

function commitShareMutation(executionId, mutationEpoch) {
  const state = getShareMutationState(executionId);
  if (state.epoch !== mutationEpoch) {
    state.needsReconcile = true;
    return false;
  }
  state.epoch += 1;
  return true;
}

function markShareReconcileNeeded(executionId) {
  const state = getShareMutationState(executionId);
  state.needsReconcile = true;
}

function finishShareMutation(executionId) {
  const state = getShareMutationState(executionId);
  state.activeMutations = Math.max(0, state.activeMutations - 1);
  if (state.activeMutations === 0 && state.needsReconcile) {
    state.needsReconcile = false;
    return true;
  }
  return false;
}

function enqueueShareMutation(executionId, task) {
  if (!executionId) return task();
  const state = getShareMutationState(executionId);
  const next = state.queue.catch(() => {}).then(task);
  state.queue = next.catch(() => {});
  return next;
}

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

export const runShareMutationKey = (executionId, action = null) =>
  action
    ? ["simulation-run-share-mutation", executionId, action]
    : ["simulation-run-share-mutation", executionId];

export const runShareMutationScopeId = (executionId) =>
  executionId ? `simulation-run-share:${executionId}` : undefined;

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

export async function fetchRunShare(executionId, { signal } = {}) {
  try {
    const response = await axios.get(runSharePath(executionId), { signal });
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

export async function fetchSharedRunReport(token, { signal } = {}) {
  const response = await axios.get(sharedRunReportPath(token), {
    headers: { ...UNAUTHENTICATED_HEADERS },
    signal,
  });
  return response.data;
}

export function useRunShare(executionId, { enabled = true } = {}) {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: runShareKey(executionId),
    queryFn: async ({ signal }) => {
      const startEpoch = getShareEpoch(executionId);
      const startedDuringMutation = hasActiveShareMutation(executionId);
      try {
        const result = await fetchRunShare(executionId, { signal });
        if (
          startedDuringMutation ||
          getShareEpoch(executionId) !== startEpoch ||
          hasActiveShareMutation(executionId)
        ) {
          const cached = queryClient.getQueryData(runShareKey(executionId));
          return cached === undefined ? null : cached;
        }
        return result;
      } catch (error) {
        if (
          startedDuringMutation ||
          getShareEpoch(executionId) !== startEpoch ||
          hasActiveShareMutation(executionId)
        ) {
          const cached = queryClient.getQueryData(runShareKey(executionId));
          return cached === undefined ? null : cached;
        }
        throw error;
      }
    },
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

export function useRunShareMutationState(executionId) {
  const keyTarget = executionId || "__none__";
  const creatingCount = useIsMutating({
    mutationKey: runShareMutationKey(
      keyTarget,
      RUN_SHARE_MUTATION_ACTION.CREATE,
    ),
  });
  const revokingCount = useIsMutating({
    mutationKey: runShareMutationKey(
      keyTarget,
      RUN_SHARE_MUTATION_ACTION.REVOKE,
    ),
  });
  if (!executionId) {
    return { isCreating: false, isRevoking: false, isMutating: false };
  }
  const isCreating = creatingCount > 0;
  const isRevoking = revokingCount > 0;
  return {
    isCreating,
    isRevoking,
    isMutating: isCreating || isRevoking || hasActiveShareMutation(executionId),
  };
}

export function useCreateRunShare(executionId) {
  const queryClient = useQueryClient();
  const scopeId = runShareMutationScopeId(executionId);
  return useMutation({
    mutationKey: runShareMutationKey(
      executionId,
      RUN_SHARE_MUTATION_ACTION.CREATE,
    ),
    ...(scopeId ? { scope: { id: scopeId } } : {}),
    mutationFn: ({
      executionId: overrideId,
      expiresInDays = RUN_SHARE_EXPIRY_DAYS.NEVER,
    } = {}) => {
      const targetId = overrideId ?? executionId;
      return enqueueShareMutation(targetId, () =>
        createRunShare(targetId, { expiresInDays }),
      );
    },
    meta: { errorHandled: true },
    onMutate: async (variables) => {
      const targetId = variables?.executionId ?? executionId;
      if (!targetId) return {};
      const mutationEpoch = beginShareMutation(targetId);
      await queryClient.cancelQueries({ queryKey: runShareKey(targetId) });
      return { targetId, mutationEpoch };
    },
    onSuccess: (share, variables, context) => {
      const targetId =
        context?.targetId ?? variables?.executionId ?? executionId;
      if (!targetId) return;
      if (
        context?.mutationEpoch !== undefined &&
        !commitShareMutation(targetId, context.mutationEpoch)
      ) {
        return;
      }
      queryClient.setQueryData(runShareKey(targetId), share ?? null);
    },
    onError: (_, variables, context) => {
      const targetId =
        context?.targetId ?? variables?.executionId ?? executionId;
      if (targetId) {
        markShareReconcileNeeded(targetId);
      }
    },
    onSettled: (_, __, variables, context) => {
      const targetId =
        context?.targetId ?? variables?.executionId ?? executionId;
      if (targetId && finishShareMutation(targetId)) {
        queryClient.invalidateQueries({ queryKey: runShareKey(targetId) });
      }
    },
  });
}

export function useRevokeRunShare(executionId) {
  const queryClient = useQueryClient();
  const scopeId = runShareMutationScopeId(executionId);
  return useMutation({
    mutationKey: runShareMutationKey(
      executionId,
      RUN_SHARE_MUTATION_ACTION.REVOKE,
    ),
    ...(scopeId ? { scope: { id: scopeId } } : {}),
    mutationFn: ({ executionId: overrideId } = {}) => {
      const targetId = overrideId ?? executionId;
      return enqueueShareMutation(targetId, () => revokeRunShare(targetId));
    },
    meta: { errorHandled: true },
    onMutate: async (variables) => {
      const targetId = variables?.executionId ?? executionId;
      if (!targetId) return {};
      const mutationEpoch = beginShareMutation(targetId);
      await queryClient.cancelQueries({ queryKey: runShareKey(targetId) });
      return { targetId, mutationEpoch };
    },
    onSuccess: (_, variables, context) => {
      const targetId =
        context?.targetId ?? variables?.executionId ?? executionId;
      if (!targetId) return;
      if (
        context?.mutationEpoch !== undefined &&
        !commitShareMutation(targetId, context.mutationEpoch)
      ) {
        return;
      }
      queryClient.setQueryData(runShareKey(targetId), null);
      queryClient.removeQueries({
        queryKey: ["simulation-shared-run-report"],
      });
    },
    onError: (_, variables, context) => {
      const targetId =
        context?.targetId ?? variables?.executionId ?? executionId;
      if (targetId) {
        markShareReconcileNeeded(targetId);
      }
    },
    onSettled: (_, __, variables, context) => {
      const targetId =
        context?.targetId ?? variables?.executionId ?? executionId;
      if (targetId && finishShareMutation(targetId)) {
        queryClient.invalidateQueries({ queryKey: runShareKey(targetId) });
      }
    },
  });
}

export function useSharedRunReport(token, { enabled = true } = {}) {
  const normalizedToken = typeof token === "string" ? token.trim() : "";
  const query = useQuery({
    queryKey: sharedRunReportKey(normalizedToken),
    queryFn: ({ signal }) => fetchSharedRunReport(normalizedToken, { signal }),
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
