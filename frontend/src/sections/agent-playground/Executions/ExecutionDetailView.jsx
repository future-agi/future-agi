import ErrorState from "src/components/error-state";
import React, { useCallback, useEffect, useRef, useState } from "react";
import { Box, CircularProgress, Typography } from "@mui/material";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import { AgentGraph } from "src/components/AgentGraph";
import { isSelectableExecutionNode } from "src/components/AgentGraph/nodeUtils";
import NodeOutputDetail from "../AgentBuilder/RunAgentPanel/NodeOutputDetail";
import NodeErrorAlert from "../AgentBuilder/RunAgentPanel/NodeErrorAlert";
import NodeOutputListView from "../AgentBuilder/RunAgentPanel/NodeOutputListView";
import ResizablePanels from "src/components/resizablePanels/ResizablePanels";
import { useGetExecutionDetail } from "src/api/agent-playground/agent-playground";
import useResolvedExecution from "../hooks/useResolvedExecution";
import useLoadNodeTemplates from "../nodeKit/useLoadNodeTemplates";
import { latestStepId } from "../hooks/useResolvedExecution";
import {
  EXECUTION_STATUS,
  isNotRefusedQuery,
} from "../utils/workflowExecution";

export default function ExecutionDetailView({ graphId, executionId }) {
  const queryClient = useQueryClient();
  // The step detail picks its run-output renderer from the node templates.
  useLoadNodeTemplates();
  const {
    data: executionData,
    isLoading,
    isError,
  } = useGetExecutionDetail(graphId, executionId);

  const [selectedNodeId, setSelectedNodeId] = useState(null);
  const pickedRef = useRef(false); // the user picked the selected step
  const {
    nodeExecutionId: selectedNodeExecutionId,
    resolvedExecutionId,
    resolvedRunStatus,
    listNodes,
  } = useResolvedExecution({ selectedNodeId, executionData, executionId });

  // Invalidate executions list and node details when polling reaches terminal status
  const prevStatusRef = useRef(null);
  const nodeStatusesRef = useRef({});
  useEffect(() => {
    prevStatusRef.current = null;
    nodeStatusesRef.current = {};
    pickedRef.current = false;
  }, [executionId]);
  useEffect(() => {
    const status = executionData?.status?.toLowerCase();
    if (!status || status === prevStatusRef.current) return;
    prevStatusRef.current = status;

    if (
      status === EXECUTION_STATUS.SUCCESS ||
      status === EXECUTION_STATUS.ERROR ||
      status === EXECUTION_STATUS.FAILED
    ) {
      queryClient.invalidateQueries({
        queryKey: ["agent-playground", "graph-executions", graphId],
      });
    }
  }, [executionData, graphId, queryClient]);

  // Invalidate node-execution-detail when individual nodes reach terminal
  // status, unless its read was refused
  useEffect(() => {
    if (!executionId || !executionData?.nodes) return;

    const newNodeStatuses = {};
    for (const node of executionData.nodes) {
      const nodeExecution = node.node_execution;
      const currentStatus = nodeExecution?.status?.toLowerCase();
      const nodeExecId = nodeExecution?.id;
      const prevNodeStatus = nodeStatusesRef.current[node.id];

      if (nodeExecId && currentStatus && currentStatus !== prevNodeStatus) {
        const isTerminal =
          currentStatus === EXECUTION_STATUS.SUCCESS ||
          currentStatus === EXECUTION_STATUS.ERROR ||
          currentStatus === EXECUTION_STATUS.FAILED ||
          currentStatus === EXECUTION_STATUS.SKIPPED;
        if (isTerminal) {
          queryClient.invalidateQueries({
            queryKey: [
              "agent-playground",
              "node-execution-detail",
              executionId,
              nodeExecId,
            ],
            predicate: isNotRefusedQuery,
          });
        }
      }
      newNodeStatuses[node.id] = currentStatus;
    }
    nodeStatusesRef.current = newNodeStatuses;
  }, [executionData, executionId, queryClient]);

  // Auto-select the latest started step unless a picked step has a record
  useEffect(() => {
    pickedRef.current &&= !!selectedNodeExecutionId;
    if (!pickedRef.current) setSelectedNodeId(latestStepId(listNodes));
  }, [listNodes, selectedNodeId, selectedNodeExecutionId]);

  const handleGraphNodeClick = useCallback((_event, node) => {
    if (!isSelectableExecutionNode(node)) return;
    pickedRef.current = true;
    setSelectedNodeId(node.id);
  }, []);

  if (!executionId) {
    return (
      <Box
        sx={{
          flex: 1,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Typography typography="s2" color="text.secondary">
          Select an execution to view details
        </Typography>
      </Box>
    );
  }

  if (isLoading) {
    return (
      <Box
        sx={{
          flex: 1,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexDirection: "column",
          gap: 1,
        }}
      >
        <CircularProgress size={28} />
        <Typography typography="s2" color="text.secondary">
          Loading execution details...
        </Typography>
      </Box>
    );
  }

  const isPending =
    executionData?.status?.toLowerCase() === "pending" &&
    !selectedNodeExecutionId;

  if (isError) {
    return (
      <ErrorState title="Failed to load execution details" sx={{ flex: 1 }} />
    );
  }

  // A run can fail before any step starts (a missing input): then no step
  // carries the reason, only the run does.
  const status = executionData?.status?.toLowerCase();
  const runError =
    status === EXECUTION_STATUS.FAILED || status === EXECUTION_STATUS.ERROR
      ? executionData.error_message
      : null;
  return (
    <Box
      sx={{
        flex: 1,
        minWidth: 0,
        height: "100%",
        display: "flex",
        flexDirection: "column",
      }}
    >
      {runError && (
        <Box
          sx={{
            px: 1.5,
            pt: 1.5,
            flexShrink: 0,
            maxHeight: "40%",
            overflow: "auto",
          }}
        >
          <NodeErrorAlert title="Run failed" errorMessage={runError} />
        </Box>
      )}
      <Box sx={{ flex: 1, minHeight: 0 }}>
        <ResizablePanels
          initialLeftWidth={50}
          minLeftWidth={15}
          maxLeftWidth={80}
          leftPanel={
            <AgentGraph
              executionData={executionData}
              onNodeClick={handleGraphNodeClick}
              selectedNodeId={selectedNodeId}
            />
          }
          rightPanel={
            isPending ? (
              <Box
                sx={{
                  flex: 1,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  flexDirection: "column",
                  gap: 1,
                  height: "100%",
                }}
              >
                <CircularProgress size={24} />
                <Typography typography="s2" color="text.secondary">
                  Execution is waiting to start
                </Typography>
              </Box>
            ) : (
              <Box sx={{ display: "flex", height: "100%" }}>
                <NodeOutputListView
                  showTitle={false}
                  nodes={listNodes}
                  selectedNodeId={selectedNodeId}
                  onNodeSelect={(id) => handleGraphNodeClick(null, { id })}
                />
                <Box sx={{ flex: 1, minWidth: 0, overflow: "auto" }}>
                  <NodeOutputDetail
                    executionId={resolvedExecutionId}
                    nodeExecutionId={selectedNodeExecutionId}
                    runStatus={resolvedRunStatus}
                  />
                </Box>
              </Box>
            )
          }
        />
      </Box>
    </Box>
  );
}

ExecutionDetailView.propTypes = {
  graphId: PropTypes.string.isRequired,
  executionId: PropTypes.string,
};
