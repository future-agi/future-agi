import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import { agentKeys } from "src/api/agents/agentKeys";
import { myEnvironmentsListKey } from "./environments";
import { environmentVersionsKey } from "./versions";

const retryPath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/build/retry/", {
    id: envId,
  });

const resumePath = (envId) =>
  apiPath("/simulate/api/harness-environments/{id}/build/resume/", {
    id: envId,
  });

export const retryBuild = async (envId, { startOver = false } = {}) =>
  (
    await axios.post(
      retryPath(envId),
      startOver ? { start_over: true } : {},
    )
  ).data;

export const resumeBuild = async (envId, body = {}) =>
  (await axios.post(resumePath(envId), body)).data;

export const invalidateBuildQueries = (queryClient, envId) =>
  Promise.all([
    queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(envId) }),
    queryClient.invalidateQueries({
      queryKey: ["harness-environment", envId],
    }),
    queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() }),
    queryClient.invalidateQueries({ queryKey: environmentVersionsKey(envId) }),
    queryClient.invalidateQueries({ queryKey: agentKeys.allEnvironments }),
    queryClient.invalidateQueries({ queryKey: agentKeys.details }),
    queryClient.invalidateQueries({ queryKey: agentKeys.connected }),
  ]);

export function useRetryBuild(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (options) => retryBuild(envId, options || {}),
    onSettled: () => invalidateBuildQueries(queryClient, envId),
  });
}

export function useResumeBuild(envId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    gcTime: 0,
    mutationFn: (payload) => resumeBuild(envId, payload),
    onSettled: () => invalidateBuildQueries(queryClient, envId),
  });
}
