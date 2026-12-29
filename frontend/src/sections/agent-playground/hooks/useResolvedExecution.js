import { useMemo } from "react";
import { nodeTypeOfApiNode } from "../nodeKit/constants";

const getNodeExecution = (node) => node?.nodeExecution || node?.node_execution;
const getSubGraph = (node) => node?.subGraph || node?.sub_graph;
// A step has run once its record is past pending; a skipped step never ran.
const ran = (node) =>
  !/^(pending|skipped)$/i.test(getNodeExecution(node)?.status ?? "pending");

// Walk a `parentId__innerId__...` id from the run to its node and owning run.
const findByPath = (root, path) => {
  let node = { subGraph: root };
  let graph;
  for (const id of (path ?? "").split("__")) {
    graph = getSubGraph(node);
    node = graph?.nodes?.find((n) => n.id === id);
  }
  return { node, graphId: graph?.id };
};

const getStart = (exec) => exec?.started_at ?? exec?.startedAt;
const getDurationMs = (exec) => {
  const start = getStart(exec);
  const end = exec?.completed_at ?? exec?.completedAt;
  const ms = Date.parse(end) - Date.parse(start);
  return Number.isFinite(ms) ? ms : undefined;
};

const toListRow = (node, id) => ({
  id,
  name: node.name,
  type: nodeTypeOfApiNode(node),
  duration: getDurationMs(getNodeExecution(node)),
  startedAt: Date.parse(getStart(getNodeExecution(node))) || 0,
});

// Steps in the order they started (the run's own started_at); a step with no
// reported start keeps its graph position after the started ones.
const byStart = (a, b) =>
  (a.startedAt || Infinity) - (b.startedAt || Infinity) || 0;

const buildNodeOutputRows = (graph, prefix = "") =>
  (graph?.nodes ?? [])
    .filter(ran)
    .map((node) => ({
      ...toListRow(node, prefix + node.id),
      children: buildNodeOutputRows(getSubGraph(node), `${prefix}${node.id}__`),
    }))
    .sort(byStart);

const flat = (rows) => rows.flatMap((r) => [r, ...flat(r.children ?? [])]);
// Id of the latest started step at any depth (a tie goes to the later row).
export const latestStepId = (rows) => {
  const byStart = flat(rows).sort((a, b) => a.startedAt - b.startedAt);
  return byStart.at(-1)?.id ?? null;
};

const isLive = (status) =>
  ["pending", "running"].includes(String(status ?? "").toLowerCase());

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

  // Status of the execution that owns the step: the run's, or for a
  // sub-agent step (at any depth) the first enclosing sub-agent's own once
  // it has finished, so its step stops polling while the run goes on.
  const resolvedRunStatus = useMemo(() => {
    const runStatus = executionData?.status;
    if (!isLive(runStatus) || !selectedNodeId?.includes("__")) {
      return runStatus;
    }
    let graph = executionData;
    for (const id of selectedNodeId.split("__").slice(0, -1)) {
      graph = getSubGraph(graph?.nodes?.find((n) => n.id === id));
      const ownerStatus = graph?.status;
      if (ownerStatus && !isLive(ownerStatus)) return ownerStatus;
    }
    return runStatus;
  }, [selectedNodeId, executionData]);

  const listNodes = useMemo(
    () => buildNodeOutputRows(executionData),
    [executionData],
  );

  return { nodeExecutionId, resolvedExecutionId, resolvedRunStatus, listNodes };
}
