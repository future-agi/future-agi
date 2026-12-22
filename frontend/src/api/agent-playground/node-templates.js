import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { setNodeTemplates } from "../../sections/agent-playground/nodeKit/templateStore";
import { templatesToPaletteCards } from "../../sections/agent-playground/nodeKit/templateShape";

/**
 * Hook for fetching graphs that can be referenced as agent nodes.
 * @param {string} graphId - The current graph's ID
 * @param {object} options - Additional react-query options
 */
export const useGetReferenceableGraphs = (graphId, options = {}) =>
  useQuery({
    queryKey: ["agent-playground", "referenceable-graphs", graphId],
    queryFn: () =>
      axios.get(endpoints.agentPlayground.referenceableGraphs(graphId)),
    select: (res) => res.data?.result?.graphs ?? [],
    staleTime: 30 * 1000,
    enabled: !!graphId,
    ...options,
  });

export const NODE_TEMPLATES_QUERY_KEY = ["agent-playground", "node-templates"];

// Every fetch also fills the node-template store, which the canvas, drawer,
// store and payload builders read without a query client.
const fetchNodeTemplates = async () => {
  const res = await axios.get(endpoints.agentPlayground.nodeTemplates);
  setNodeTemplates(res.data?.result?.node_templates ?? []);
  return res;
};

/**
 * Hook for fetching node templates (all of them, disabled ones included).
 * Returns the palette cards: templates the server lists for the palette, in
 * the served order, as { id, node_template_id, title, description, group,
 * iconSrc | icon, color }.
 * @param {object} options - Additional react-query options
 */
export const useGetNodeTemplates = (options = {}) =>
  useQuery({
    queryKey: NODE_TEMPLATES_QUERY_KEY,
    queryFn: fetchNodeTemplates,
    select: (res) =>
      templatesToPaletteCards(res.data?.result?.node_templates ?? []),
    staleTime: 60 * 1000,
    ...options,
  });
