import { useCallback, useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { agentKeys } from "src/api/agents/agentKeys";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import axios from "src/utils/axios";
import { refreshEnvironmentViews } from "./environmentViews";
import { LIVE_POLL_INTERVAL_MS, LIVE_RUN_STATUS } from "./liveRun.constants";

export { LIVE_RUN_STATUS, isTerminalLiveRunStatus } from "./liveRun.constants";

export const RUN_GROUP_MEMBER_CREATE_STATUS = Object.freeze({
  QUEUED: "queued",
  FAILED: "failed",
});

export const RUN_GROUP_ACTIVE_STATUSES = new Set([
  LIVE_RUN_STATUS.QUEUED,
  LIVE_RUN_STATUS.RUNNING,
  LIVE_RUN_STATUS.STOP_REQUESTED,
]);

export const RUN_GROUP_MAX_ENVIRONMENTS = 20;
export const RUN_GROUP_POLL_INTERVAL_MS = LIVE_POLL_INTERVAL_MS;
export const RUN_GROUP_ERROR_RETRY_BASE_MS = 6000;
export const RUN_GROUP_ERROR_MAX_BACKOFF_MS = 30000;
export const RUN_GROUP_MAX_CONSECUTIVE_POLL_ERRORS = 5;

const NON_RECOVERABLE_HTTP_STATUSES = new Set([400, 401, 403, 404, 410, 422]);
const PENDING_RUN_GROUP_STORAGE_KEY = "fi.simulate.runGroup.pendingSubmissions";

const pendingSubmissionsByEnvId = new Map();

function readStoragePendingSubmissions() {
  try {
    if (typeof window === "undefined" || !window.sessionStorage) {
      return {};
    }
    const raw = window.sessionStorage.getItem(PENDING_RUN_GROUP_STORAGE_KEY);
    if (!raw) {
      return {};
    }
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function writeStoragePendingSubmissions(records) {
  try {
    if (typeof window === "undefined" || !window.sessionStorage) {
      return;
    }
    if (!records || Object.keys(records).length === 0) {
      window.sessionStorage.removeItem(PENDING_RUN_GROUP_STORAGE_KEY);
      return;
    }
    window.sessionStorage.setItem(
      PENDING_RUN_GROUP_STORAGE_KEY,
      JSON.stringify(records),
    );
  } catch {
    // Ignore storage quota / privacy mode failures; in-memory Map still holds state.
  }
}

export function buildRunGroupSubmissionSignature({
  environmentIds = [],
  trials = 1,
  agentVersionId = null,
} = {}) {
  const sortedIds = [...environmentIds].filter(Boolean).sort().join(",");
  return `${sortedIds}|t:${trials ?? 1}|av:${agentVersionId ?? ""}`;
}

function normalizeStoredPendingEntry(entry) {
  if (!entry || typeof entry !== "object" || !entry.idempotencyKey) {
    return null;
  }
  const normalizedPayload = entry.payload
    ? normalizeCreateRunGroupPayload(entry.payload)
    : normalizeCreateRunGroupPayload({
        environment_ids: entry.environmentIds,
        trials: entry.trials,
        agent_version_id: entry.agentVersionId,
      });

  if (
    !Array.isArray(normalizedPayload.environment_ids) ||
    normalizedPayload.environment_ids.length === 0
  ) {
    return null;
  }

  return {
    payload: normalizedPayload,
    environmentIds: [...normalizedPayload.environment_ids],
    selectedEnvironments: Array.isArray(entry.selectedEnvironments)
      ? entry.selectedEnvironments.map((item) => ({
          id: item.id,
          name: item.name,
        }))
      : [],
    trials: normalizedPayload.trials ?? entry.trials ?? 1,
    agentVersionId:
      normalizedPayload.agent_version_id ?? entry.agentVersionId ?? null,
    agentVersionLabel: entry.agentVersionLabel ?? null,
    signature:
      entry.signature ||
      buildRunGroupSubmissionSignature({
        environmentIds: normalizedPayload.environment_ids,
        trials: normalizedPayload.trials ?? entry.trials ?? 1,
        agentVersionId:
          normalizedPayload.agent_version_id ?? entry.agentVersionId ?? null,
      }),
    idempotencyKey: entry.idempotencyKey,
  };
}

export function getPendingRunGroupSubmission(sourceEnvId) {
  if (!sourceEnvId) {
    return null;
  }
  if (pendingSubmissionsByEnvId.has(sourceEnvId)) {
    return pendingSubmissionsByEnvId.get(sourceEnvId);
  }
  const stored = readStoragePendingSubmissions();
  const normalized = normalizeStoredPendingEntry(stored[sourceEnvId] ?? null);
  if (normalized) {
    pendingSubmissionsByEnvId.set(sourceEnvId, normalized);
  }
  return normalized;
}

export function savePendingRunGroupSubmission(sourceEnvId, entry) {
  if (!sourceEnvId || !entry) {
    return;
  }
  const normalized = normalizeStoredPendingEntry(entry);
  if (!normalized) {
    return;
  }
  pendingSubmissionsByEnvId.set(sourceEnvId, normalized);
  const stored = readStoragePendingSubmissions();
  stored[sourceEnvId] = normalized;
  writeStoragePendingSubmissions(stored);
}

export function clearPendingRunGroupSubmission(sourceEnvId) {
  if (!sourceEnvId) {
    return;
  }
  pendingSubmissionsByEnvId.delete(sourceEnvId);
  const stored = readStoragePendingSubmissions();
  if (Object.hasOwn(stored, sourceEnvId)) {
    delete stored[sourceEnvId];
    writeStoragePendingSubmissions(stored);
  }
}

export function resetAllPendingRunGroupSubmissions() {
  pendingSubmissionsByEnvId.clear();
  writeStoragePendingSubmissions({});
}

export function resolveOrCreatePendingRunGroupSubmission(
  sourceEnvId,
  {
    environmentIds = [],
    selectedEnvironments = [],
    trials = 1,
    agentVersionId = null,
    agentVersionLabel = null,
  } = {},
) {
  // Never silently replace an unresolved submission with a new key or payload.
  const existing = getPendingRunGroupSubmission(sourceEnvId);
  if (existing && existing.idempotencyKey && existing.payload) {
    return existing;
  }
  const payload = normalizeCreateRunGroupPayload({
    environment_ids: environmentIds,
    trials,
    agent_version_id: agentVersionId,
  });
  const signature = buildRunGroupSubmissionSignature({
    environmentIds: payload.environment_ids,
    trials: payload.trials ?? trials,
    agentVersionId: payload.agent_version_id ?? null,
  });
  const nextEntry = {
    payload,
    environmentIds: [...payload.environment_ids],
    selectedEnvironments: selectedEnvironments.map((item) => ({
      id: item.id,
      name: item.name,
    })),
    trials: payload.trials ?? trials,
    agentVersionId: payload.agent_version_id ?? null,
    agentVersionLabel: agentVersionLabel ?? null,
    signature,
    idempotencyKey: harnessIdempotencyKey(),
  };
  savePendingRunGroupSubmission(sourceEnvId, nextEntry);
  return nextEntry;
}

export const runGroupsCreatePath = () => apiPath("/simulate/api/run-groups/");

export const runGroupDetailPath = (groupId) =>
  apiPath("/simulate/api/run-groups/{group_id}/", { group_id: groupId });

export const runGroupKey = (groupId) => ["simulation-run-group", groupId];

/** @param {string | null} [agentDefinitionId] */
export const runGroupCandidateCountKey = (agentDefinitionId = null) => [
  "simulation-run-group-candidate-count",
  agentDefinitionId,
];

export const runGroupCandidatesKey = ({
  agentDefinitionId = null,
  search = "",
  page = 1,
  limit = 20,
} = {}) => [
  "simulation-run-group-candidates",
  agentDefinitionId,
  search,
  page,
  limit,
];

function normalizeCreateRunGroupPayload(payload = {}) {
  const {
    environment_ids: environmentIds,
    scenario_ids: scenarioIds,
    split,
    trials,
    seed,
    agent_version_id: agentVersionId,
    environment_version_id: environmentVersionId,
    suite_version_id: suiteVersionId,
  } = payload;

  return {
    environment_ids: Array.isArray(environmentIds) ? environmentIds : [],
    ...(Array.isArray(scenarioIds) ? { scenario_ids: scenarioIds } : {}),
    ...(split != null ? { split } : {}),
    ...(trials != null ? { trials } : {}),
    ...(seed != null ? { seed } : {}),
    ...(agentVersionId != null ? { agent_version_id: agentVersionId } : {}),
    ...(environmentVersionId != null
      ? { environment_version_id: environmentVersionId }
      : {}),
    ...(suiteVersionId != null ? { suite_version_id: suiteVersionId } : {}),
  };
}

export function shouldPollRunGroup(group) {
  if (!group || !Array.isArray(group.members) || group.members.length === 0) {
    return false;
  }
  return group.members.some((member) =>
    RUN_GROUP_ACTIVE_STATUSES.has(member?.status),
  );
}

export function isRecoverableRunGroupError(error) {
  if (!error) {
    return false;
  }
  const status = error.statusCode ?? error.response?.status ?? null;
  if (typeof status === "number" && NON_RECOVERABLE_HTTP_STATUSES.has(status)) {
    return false;
  }
  return true;
}

export function runGroupRefetchInterval({
  data,
  error = null,
  consecutiveErrors = 0,
} = {}) {
  if (!shouldPollRunGroup(data)) {
    return false;
  }
  if (!error) {
    return RUN_GROUP_POLL_INTERVAL_MS;
  }
  if (!isRecoverableRunGroupError(error)) {
    return false;
  }
  if (consecutiveErrors > RUN_GROUP_MAX_CONSECUTIVE_POLL_ERRORS) {
    return false;
  }
  const exponent = Math.max(0, consecutiveErrors - 1);
  return Math.min(
    RUN_GROUP_ERROR_RETRY_BASE_MS * 2 ** exponent,
    RUN_GROUP_ERROR_MAX_BACKOFF_MS,
  );
}

export async function createRunGroup(
  payload,
  idempotencyKey = harnessIdempotencyKey(),
) {
  const resolvedKey =
    typeof idempotencyKey === "string" && idempotencyKey.trim().length > 0
      ? idempotencyKey.trim()
      : harnessIdempotencyKey();

  const response = await axios.post(
    runGroupsCreatePath(),
    normalizeCreateRunGroupPayload(payload),
    {
      headers: { "Idempotency-Key": resolvedKey },
    },
  );
  return response.data;
}

export async function fetchRunGroup(groupId, { signal } = {}) {
  const response = await axios.get(runGroupDetailPath(groupId), { signal });
  return response.data;
}

export function useCreateRunGroup() {
  const queryClient = useQueryClient();

  return useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ payload, idempotencyKey }) =>
      createRunGroup(payload, idempotencyKey),
    onSuccess: (createdGroup) => {
      if (createdGroup?.group_id) {
        queryClient.invalidateQueries({
          queryKey: runGroupKey(createdGroup.group_id),
        });
      }
      refreshEnvironmentViews(queryClient);
      queryClient.invalidateQueries({ queryKey: agentKeys.allRuns });
    },
  });
}

export function useRunGroup(groupId, { enabled = true } = {}) {
  const consecutiveErrorsRef = useRef(0);

  useEffect(() => {
    consecutiveErrorsRef.current = 0;
  }, [groupId]);

  const query = useQuery({
    queryKey: runGroupKey(groupId),
    queryFn: async ({ signal }) => {
      try {
        const result = await fetchRunGroup(groupId, { signal });
        consecutiveErrorsRef.current = 0;
        return result;
      } catch (error) {
        consecutiveErrorsRef.current += 1;
        throw error;
      }
    },
    enabled: Boolean(enabled && groupId),
    staleTime: 0,
    retry: false,
    refetchInterval: (currentQuery) =>
      runGroupRefetchInterval({
        data: currentQuery.state.data,
        error: currentQuery.state.error,
        consecutiveErrors: consecutiveErrorsRef.current,
      }),
    meta: { errorHandled: true },
  });

  const retry = useCallback(() => {
    consecutiveErrorsRef.current = 0;
    return query.refetch();
  }, [query]);

  const isStaleError = Boolean(query.isError && query.data);
  const pollExhausted = Boolean(
    isStaleError &&
      (!isRecoverableRunGroupError(query.error) ||
        consecutiveErrorsRef.current > RUN_GROUP_MAX_CONSECUTIVE_POLL_ERRORS),
  );

  return {
    ...query,
    isStaleError,
    pollExhausted,
    retry,
  };
}
