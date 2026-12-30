import {
  useInfiniteQuery,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { agentKeys } from "src/api/agents/agentKeys";
import axios, { endpoints } from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";

/**
 * A version as its routes serve it: always with its id and number, and with
 * `is_active` and `is_latest` as booleans, which the contract types as text.
 *
 * @template Version
 * @typedef {Omit<Version, "id" | "version_number" | "is_active" | "is_latest"> & {
 *   id: string,
 *   version_number: number,
 *   is_active?: boolean,
 *   is_latest?: boolean,
 * }} ServedAgentVersion
 */

/**
 * One page of an agent's versions, newest first.
 * @typedef {{
 *   count: number,
 *   next: string | null,
 *   previous: string | null,
 *   total_pages: number,
 *   current_page: number,
 *   results: ServedAgentVersion<import("src/generated/api-contracts/api.schemas").AgentVersionListResponseApi>[],
 * }} AgentVersionPage
 */

/** @param {unknown} error */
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

/**
 * @param {{
 *   selectedAgentId: string | null | undefined,
 *   refetchInterval?: import("@tanstack/react-query").UseInfiniteQueryOptions<AgentVersionPage>["refetchInterval"],
 *   refetchIntervalInBackground?: boolean,
 *   refetchOnWindowFocus?: boolean,
 *   staleTime?: number,
 * }} options
 * @returns {import("@tanstack/react-query").UseInfiniteQueryResult<import("@tanstack/react-query").InfiniteData<AgentVersionPage, number>>}
 */
export const useAgentDefinitionVersions = ({
  selectedAgentId,
  refetchInterval,
  refetchIntervalInBackground = false,
  refetchOnWindowFocus = undefined,
  refetchOnMount = undefined,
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
    ...(refetchOnMount !== undefined ? { refetchOnMount } : {}),
    ...(staleTime !== undefined ? { staleTime } : {}),
  });
};

/** @typedef {import("axios").AxiosResponse<import("src/generated/api-contracts/api.schemas").AgentVersionCreateResponseApi>} VersionCreated */

/**
 * @param {{
 *   agentDefinitionId: string | undefined,
 *   onSuccess?: (response: VersionCreated) => void,
 *   errorHandled?: boolean,
 * }} options
 * @returns {import("@tanstack/react-query").UseMutationResult<VersionCreated, Error, import("src/generated/api-contracts/api.schemas").AgentVersionCreateRequestApi | void>}
 */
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

/** @typedef {import("axios").AxiosResponse<import("src/generated/api-contracts/api.schemas").AgentDefinitionCreateResponseApi>} AgentCreated */

/**
 * @param {{
 *   onSuccess?: (response: AgentCreated) => void,
 *   onError?: (error: Error) => void,
 *   networkMode?: import("@tanstack/react-query").NetworkMode,
 * }} [options]
 * @returns {import("@tanstack/react-query").UseMutationResult<AgentCreated, Error, import("src/generated/api-contracts/api.schemas").AgentDefinitionCreateRequestApi>}
 */
export const useCreateAgentDefinition = ({
  onSuccess,
  onError,
  networkMode,
} = {}) => {
  const queryClient = useQueryClient();
  return useMutation({
    networkMode,
    mutationFn: (payload) =>
      axios.post(endpoints.agentDefinitions.create, payload),
    // Creation may have committed before its response failed.
    retry: false,
    meta: { errorHandled: Boolean(onError) },
    onSuccess: (response) => {
      queryClient.invalidateQueries({ queryKey: agentKeys.allDefinitions });
      queryClient.invalidateQueries({ queryKey: agentKeys.definitionPages });
      onSuccess?.(response);
    },
    onError,
  });
};
