import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  agentKeys,
  type AgentDefinitionPageParams,
} from "src/api/agents/agentKeys";
import type {
  AgentDefinitionListPaginatedResponseApi,
  AgentDefinitionListResponseApi,
} from "src/generated/api-contracts/api.schemas";
import axios, { endpoints } from "src/utils/axios";

export function useAgentDefinitionPage({
  page,
  pageSize,
  search,
}: AgentDefinitionPageParams) {
  return useQuery({
    queryKey: agentKeys.definitionPage({ page, pageSize, search }),
    queryFn: async ({ signal }) =>
      (
        await axios.get<AgentDefinitionListPaginatedResponseApi>(
          endpoints.agentDefinitions.list,
          { params: { page: page + 1, limit: pageSize, search }, signal },
        )
      ).data,
    placeholderData: keepPreviousData,
    // The page shows its own error with Try again: no second toast.
    meta: { errorHandled: true },
  });
}

async function fetchAllAgentDefinitions(signal: AbortSignal) {
  const agents: AgentDefinitionListResponseApi[] = [];
  let page = 1;
  let totalPages = 1;
  while (page <= totalPages) {
    const { data } = await axios.get<AgentDefinitionListPaginatedResponseApi>(
      endpoints.agentDefinitions.list,
      { params: { page }, signal },
    );
    agents.push(...data.results);
    totalPages = data.total_pages;
    page += 1;
  }
  return agents;
}

/** Every agent definition, for a picker that searches them on the client. */
export function useAllAgentDefinitions() {
  return useQuery({
    queryKey: agentKeys.allDefinitions,
    queryFn: ({ signal }) => fetchAllAgentDefinitions(signal),
  });
}

export function useAgentTestAnalytics(
  agentDefinitionId?: string,
  versionId?: string,
) {
  return useQuery({
    queryKey: agentKeys.testAnalytics(agentDefinitionId, versionId),
    queryFn: async ({ signal }) =>
      (
        await axios.get<{ result?: unknown[] }>(
          endpoints.agentDefinitions.getTestAnalytics(
            agentDefinitionId,
            versionId,
          ),
          { signal },
        )
      ).data?.result || [],
    enabled: !!agentDefinitionId && !!versionId,
  });
}
