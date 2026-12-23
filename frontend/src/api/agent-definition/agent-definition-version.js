import {
  useInfiniteQuery,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { agentKeys } from "src/api/agents/agentKeys";
import axios, { endpoints } from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";

export function getAgentDefinitionCreationErrorMessage(error) {
  const fallback =
    "Agent definition creation could not be confirmed. Check the agent definitions before trying again.";
  const statusCode = Number(
    error?.response?.status || error?.statusCode || error?.status,
  );
  // A failed response can follow a committed creation. Never echo a server
  // failure, even if its body carries a normally user-facing error code.
  if (!(statusCode >= 400 && statusCode < 500)) return fallback;
  return getSafeActionErrorMessage(error, fallback);
}

export const useAgentDefinitionVersions = ({
  selectedAgentId,
  refetchInterval,
  refetchIntervalInBackground = false,
  refetchOnWindowFocus = undefined,
  staleTime = undefined,
}) => {
  return useInfiniteQuery({
    queryKey: agentKeys.versionList(selectedAgentId),
    queryFn: async ({ pageParam = 1, signal }) => {
      const res = await axios.get(
        endpoints.agentDefinitions.versions(selectedAgentId),
        {
          params: {
            page: pageParam,
            limit: 10,
          },
          signal,
        },
      );
      return res.data;
    },
    getNextPageParam: (lastPage) => {
      return lastPage.next ? lastPage.current_page + 1 : undefined;
    },
    initialPageParam: 1,
    enabled: !!selectedAgentId,
    refetchInterval,
    refetchIntervalInBackground,
    ...(refetchOnWindowFocus !== undefined ? { refetchOnWindowFocus } : {}),
    ...(staleTime !== undefined ? { staleTime } : {}),
  });
};

// create agent definition version
export const useCreateAgentDefinitionVersion = ({
  agentDefinitionId,
  onSuccess = undefined,
  errorHandled = false,
}) => {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload) =>
      axios.post(
        endpoints.agentDefinitions.createVersion(agentDefinitionId),
        payload,
      ),
    meta: { errorHandled },
    onSuccess: (response) => {
      queryClient.invalidateQueries({
        queryKey: agentKeys.versionList(agentDefinitionId),
      });
      // Both lists carry each agent's latest version.
      queryClient.invalidateQueries({ queryKey: agentKeys.allDefinitions });
      queryClient.invalidateQueries({ queryKey: agentKeys.definitionPages });
      onSuccess?.(response);
    },
  });
};

// create agent definition
export const useCreateAgentDefinition = ({ onSuccess, onError } = {}) => {
  return useMutation({
    mutationFn: (payload) =>
      axios.post(endpoints.agentDefinitions.create, payload),
    // Creation may have committed before its response failed.
    retry: false,
    meta: { errorHandled: Boolean(onError) },
    onSuccess,
    onError,
  });
};
