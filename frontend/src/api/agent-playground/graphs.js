import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { format } from "date-fns";
import axios, { endpoints } from "src/utils/axios";

// Shared mapping from API response → currentAgent store shape.
// Uses snake_case to match the store fields written by updateVersion(),
// so consumers like NodeDrawer / GraphView / useSaveDraft can read a single
// consistent shape regardless of which code path hydrated currentAgent.
export const mapGraphToAgent = (result) => ({
  id: result?.id,
  version_id: result?.active_version?.id,
  version_number: result?.active_version?.version_number,
  version_name: result?.active_version?.version_number
    ? `Version ${result.active_version.version_number}`
    : "",
  name: result?.name,
  description: result?.description,
  max_concurrent_nodes: result?.max_concurrent_nodes ?? 10,
  created_at: result?.created_at,
  updated_at: result?.updated_at,
  is_draft: result?.active_version?.status === "draft",
  version_status: result?.active_version?.status,
});

/**
 * Hook for creating a new graph and navigating to the builder.
 * The graph is named with the current datetime so it's always unique.
 *
 * @param {Object} options
 * @param {Function} options.navigate        - useNavigate() from react-router
 * @param {Function} options.setCurrentAgent - store setter for the active agent
 * @param {Function} [options.onSuccess]     - optional callback after navigation
 */
export const useCreateGraph = ({
  navigate,
  setCurrentAgent,
  onSuccess,
  ...restOptions
} = {}) => {
  const queryClient = useQueryClient();

  return useMutation({
    ...restOptions,
    mutationFn: () => {
      const now = new Date();
      return axios.post(endpoints.agentPlayground.createGraph, {
        name: `Agent ${format(now, "MMM dd, yyyy h:mm a")}`,
        description: `Created on ${format(now, "MMM dd, yyyy 'at' h:mm a")}`,
      });
    },
    onSuccess: async (res) => {
      const invalidation = queryClient.invalidateQueries({
        queryKey: ["agent-playground", "graphs"],
      });
      const result = res.data?.result;
      if (!result) {
        await invalidation;
        return;
      }
      const agent = mapGraphToAgent(result);
      setCurrentAgent?.(agent);
      const versionQuery = result.active_version?.id
        ? `?version=${result.active_version.id}`
        : "";
      navigate?.(
        `/dashboard/agents/playground/${result.id}/build${versionQuery}`,
      );
      await invalidation;
      return onSuccess?.(agent);
    },
  });
};

/**
 * Hook for fetching the list of agent playground graphs
 * @param {object} options - Additional react-query options
 */
export const useGetGraphsList = (options = {}) =>
  useQuery({
    queryKey: ["agent-playground", "graphs"],
    queryFn: () => axios.get(endpoints.agentPlayground.listGraphs),
    select: (res) =>
      (res.data?.result?.graphs ?? []).map((graph) => ({
        id: graph.id,
        name: graph.name,
        description: graph.description,
        noOfNodes: graph.node_count || 0,
        createdBy: graph.created_by?.name ?? "",
        collaborators: [],
        created: graph.created_at,
        updated: graph.updated_at,
      })),
    staleTime: 30 * 1000,
    ...options,
  });

/**
 * Hook for fetching a single graph's detail and mapping it to the agent store shape.
 * Used by AgentPlaygroundView when navigating from the list (no currentAgent in store).
 * @param {string} graphId
 * @param {object} options - Additional react-query options
 */
export const useGetGraphDetail = (graphId, options = {}) =>
  useQuery({
    queryKey: ["agent-playground", "graph", graphId],
    queryFn: () => axios.get(endpoints.agentPlayground.graphDetail(graphId)),
    select: (res) => mapGraphToAgent(res.data?.result),
    staleTime: 30 * 1000,
    enabled: !!graphId,
    ...options,
  });

/**
 * Hook for updating graph metadata (name, description).
 * Caller is responsible for optimistic store updates and rollback on error.
 * @param {object} options - useMutation options
 */
export const useUpdateGraph = (options = {}) => {
  const queryClient = useQueryClient();
  const { onSuccess, ...restOptions } = options;

  return useMutation({
    ...restOptions,
    mutationFn: ({ id, ...data }) =>
      axios.patch(endpoints.agentPlayground.updateGraph(id), data),
    onSuccess: async (res, variables, context) => {
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: ["agent-playground", "graph", variables.id],
        }),
        queryClient.invalidateQueries({
          queryKey: ["agent-playground", "graphs"],
        }),
      ]);
      return onSuccess?.(res, variables, context);
    },
  });
};

/**
 * Hook for bulk deleting agent playground graphs
 * @param {object} options - useMutation options (onSuccess, onError, etc.)
 */
export const useDeleteGraphs = (options = {}) => {
  const queryClient = useQueryClient();
  const { onSuccess, ...restOptions } = options;

  return useMutation({
    ...restOptions,
    mutationFn: ({ selectAll, ids, excludeIds, search }) => {
      const body = {
        select_all: selectAll,
        ...(selectAll ? { exclude_ids: excludeIds } : { ids }),
      };
      const trimmedSearch = typeof search === "string" ? search.trim() : "";
      if (selectAll && trimmedSearch) {
        return axios.post(endpoints.agentPlayground.deleteGraphs, body, {
          params: { search: trimmedSearch },
        });
      }
      return axios.post(endpoints.agentPlayground.deleteGraphs, body);
    },
    onSuccess: async (res, variables, context) => {
      await queryClient.invalidateQueries({
        queryKey: ["agent-playground", "graphs"],
      });
      return onSuccess?.(res, variables, context);
    },
  });
};
