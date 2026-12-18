import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { format } from "date-fns";
import axios, { endpoints } from "src/utils/axios";
import { useAgentPlaygroundStore } from "src/sections/agent-playground/store/agent-playground-store";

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
  max_concurrent_nodes: result?.max_concurrent_nodes,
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
export const useCreateGraph = ({ navigate, setCurrentAgent, onSuccess } = {}) =>
  useMutation({
    mutationFn: () => {
      const now = new Date();
      return axios.post(endpoints.agentPlayground.createGraph, {
        name: `Agent ${format(now, "MMM dd, yyyy h:mm a")}`,
        description: `Created on ${format(now, "MMM dd, yyyy 'at' h:mm a")}`,
      });
    },
    onSuccess: (res) => {
      const result = res.data?.result;
      if (!result) return;
      const agent = mapGraphToAgent(result);
      setCurrentAgent?.(agent);
      navigate?.(
        `/dashboard/agents/playground/${result.id}/build?version=${result.active_version?.id}`,
      );
      onSuccess?.(agent);
    },
  });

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

const graphDetailKey = (id) => ["agent-playground", "graph", id];

// Writes `fields` onto the open agent only when it is still the graph being saved.
const patchCurrentAgent = (id, fields) => {
  const { currentAgent, setCurrentAgent } = useAgentPlaygroundStore.getState();
  if (currentAgent?.id !== id) return;
  setCurrentAgent({ ...currentAgent, ...fields });
};

/**
 * Hook for updating graph metadata (name, description, max_concurrent_nodes).
 * Optimistically patches the open agent and the graph detail cache, and
 * restores both if the request fails. These run at the mutation level, so
 * they still run when the calling component has unmounted.
 * @param {object} options - useMutation options
 */
export const useUpdateGraph = (options = {}) => {
  const queryClient = useQueryClient();
  const { onMutate, onError, onSuccess, onSettled, ...rest } = options;

  return useMutation({
    ...rest,
    mutationFn: ({ id, ...data }) =>
      axios.patch(endpoints.agentPlayground.updateGraph(id), data),
    onMutate: async (variables) => {
      const { id, ...fields } = variables;
      const agent = useAgentPlaygroundStore.getState().currentAgent;
      const previousFields =
        agent?.id === id
          ? Object.fromEntries(Object.keys(fields).map((k) => [k, agent[k]]))
          : null;
      const previousDetail = queryClient.getQueryData(graphDetailKey(id));

      patchCurrentAgent(id, fields);
      if (previousDetail?.data?.result) {
        queryClient.setQueryData(graphDetailKey(id), {
          ...previousDetail,
          data: {
            ...previousDetail.data,
            result: { ...previousDetail.data.result, ...fields },
          },
        });
      }
      const extra = await onMutate?.(variables);
      return { previousFields, previousDetail, extra };
    },
    onError: (error, variables, context) => {
      if (context?.previousFields) {
        patchCurrentAgent(variables.id, context.previousFields);
      }
      if (context?.previousDetail !== undefined) {
        queryClient.setQueryData(
          graphDetailKey(variables.id),
          context.previousDetail,
        );
      }
      onError?.(error, variables, context?.extra);
    },
    onSuccess: (res, variables, context) => {
      queryClient.invalidateQueries({ queryKey: graphDetailKey(variables.id) });
      onSuccess?.(res, variables, context?.extra);
    },
    onSettled: (data, error, variables, context) =>
      onSettled?.(data, error, variables, context?.extra),
  });
};

/**
 * Hook for bulk deleting agent playground graphs
 * @param {object} options - useMutation options (onSuccess, onError, etc.)
 */
export const useDeleteGraphs = (options = {}) =>
  useMutation({
    mutationFn: ({ selectAll, ids, excludeIds }) =>
      axios.post(endpoints.agentPlayground.deleteGraphs, {
        select_all: selectAll,
        ...(selectAll ? { exclude_ids: excludeIds } : { ids }),
      }),
    onSuccess: (...args) => options.onSuccess?.(...args),
    ...options,
  });
