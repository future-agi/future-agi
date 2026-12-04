import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import axios from "src/utils/axios";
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

export const runGroupsCreatePath = () => apiPath("/simulate/api/run-groups/");

export const runGroupDetailPath = (groupId) =>
  apiPath("/simulate/api/run-groups/{group_id}/", { group_id: groupId });

export const runGroupKey = (groupId) => ["simulation-run-group", groupId];

export const runGroupCandidatesKey = (search = "") => [
  "simulation-run-group-candidates",
  search,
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
    },
  });
}

export function useRunGroup(groupId, { enabled = true } = {}) {
  return useQuery({
    queryKey: runGroupKey(groupId),
    queryFn: ({ signal }) => fetchRunGroup(groupId, { signal }),
    enabled: Boolean(enabled && groupId),
    staleTime: 0,
    refetchInterval: (query) => {
      if (query.state.error) {
        return false;
      }
      return shouldPollRunGroup(query.state.data)
        ? RUN_GROUP_POLL_INTERVAL_MS
        : false;
    },
    meta: { errorHandled: true },
  });
}
