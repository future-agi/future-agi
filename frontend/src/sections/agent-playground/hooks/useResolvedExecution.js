import { useMemo } from "react";
import { API_NODE_TYPES, NODE_TYPES } from "../utils/constants";

const getNodeExecution = (node) => node?.nodeExecution || node?.node_execution;
const getSubGraph = (node) => node?.subGraph || node?.sub_graph;

const getDurationMs = (exec) => {
  const start = exec?.started_at ?? exec?.startedAt;
  const end = exec?.completed_at ?? exec?.completedAt;
  if (!start || !end) return undefined;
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

/**
 * Rows for NodeOutputListView: executed nodes, with executed subgraph inner
 * nodes as children. Inner row IDs use the same `parentId__innerNodeId`
 * format that useResolvedExecution resolves below.
 */
const buildNodeOutputRows = (executionData) =>
  (executionData?.nodes ?? []).filter(getNodeExecution).map((node) => ({
    ...toListRow(node, node.id),
    children: (getSubGraph(node)?.nodes ?? [])
      .filter(getNodeExecution)
      .map((inner) => toListRow(inner, `${node.id}__${inner.id}`)),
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
    if (selectedNodeId?.includes("__")) {
      const [parentId, innerOriginalId] = selectedNodeId.split("__");
      const parentNode = executionData.nodes.find((n) => n.id === parentId);
      const innerNodes = (parentNode?.subGraph || parentNode?.sub_graph)?.nodes;
      const innerNode = innerNodes?.find((n) => n.id === innerOriginalId);
      return getNodeExecution(innerNode)?.id || null;
    }
    const node = executionData.nodes.find((n) => n.id === selectedNodeId);
    return getNodeExecution(node)?.id || null;
  }, [selectedNodeId, executionData]);

  //graph execution id
  const resolvedExecutionId = useMemo(() => {
    if (!selectedNodeId || !executionData?.nodes) return executionId;
    if (selectedNodeId.includes("__")) {
      const [parentId] = selectedNodeId.split("__");
      const parentNode = executionData.nodes.find((n) => n.id === parentId);
      const subGraph = parentNode?.subGraph || parentNode?.sub_graph;
      return subGraph?.id ?? null;
    }
    return executionId;
  }, [selectedNodeId, executionData, executionId]);

  // Memoised so TreeView keeps its expand state between selections
  const listNodes = useMemo(
    () => buildNodeOutputRows(executionData),
    [executionData],
  );

  return { nodeExecutionId, resolvedExecutionId, listNodes };
}
