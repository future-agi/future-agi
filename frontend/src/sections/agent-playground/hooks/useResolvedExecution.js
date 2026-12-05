import { useMemo } from "react";
import { API_NODE_TYPES, NODE_TYPES } from "../utils/constants";

const getNodeExecution = (node) => node?.nodeExecution || node?.node_execution;
const getSubGraph = (node) => node?.subGraph || node?.sub_graph;

// Walk a `parentId__innerId__...` id from the run to its node and owning run.
export const findByPath = (root, path) => {
  let node = { subGraph: root };
  let graph;
  for (const id of (path ?? "").split("__")) {
    graph = getSubGraph(node);
    node = graph?.nodes?.find((n) => n.id === id);
  }
  return { node, graphId: graph?.id };
};

const getDurationMs = (exec) => {
  const start = exec?.started_at ?? exec?.startedAt;
  const end = exec?.completed_at ?? exec?.completedAt;
  const ms = Date.parse(end) - Date.parse(start);
  return Number.isFinite(ms) ? ms : undefined;
};

const toListRow = (node, id) => ({
  id,
  name: node.name,
  type:
    node.type === API_NODE_TYPES.SUBGRAPH
      ? NODE_TYPES.AGENT
      : NODE_TYPES.LLM_PROMPT,
  duration: getDurationMs(getNodeExecution(node)),
});

const buildNodeOutputRows = (graph, prefix = "") =>
  (graph?.nodes ?? []).filter(getNodeExecution).map((node) => ({
    ...toListRow(node, prefix + node.id),
    children: buildNodeOutputRows(getSubGraph(node), `${prefix}${node.id}__`),
  }));

/**
 * Resolve a React Flow node ID to the correct executionId and nodeExecutionId
 * for the node-execution-detail API call.
 *
 * Subgraph inner nodes use `parentId__innerNodeId` format — for those,
 * the execution context is `subGraph.id` (not the root execution).
 */
export default function useResolvedExecution({
  selectedNodeId,
  executionData,
  executionId,
}) {
  const nodeExecutionId = useMemo(() => {
    if (!selectedNodeId || !executionData?.nodes) return null;
    const { node } = findByPath(executionData, selectedNodeId);
    return getNodeExecution(node)?.id || null;
  }, [selectedNodeId, executionData]);

  //graph execution id
  const resolvedExecutionId = useMemo(() => {
    if (!selectedNodeId || !executionData?.nodes) return executionId;
    if (selectedNodeId.includes("__")) {
      return findByPath(executionData, selectedNodeId).graphId ?? null;
    }
    return executionId;
  }, [selectedNodeId, executionData, executionId]);

  const listNodes = useMemo(
    () => buildNodeOutputRows(executionData),
    [executionData],
  );

  return { nodeExecutionId, resolvedExecutionId, listNodes };
}
