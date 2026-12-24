import { Box } from "@mui/material";
import React, { useCallback, useRef, useState, useEffect } from "react";
import PropTypes from "prop-types";
import { AgentGraph } from "src/components/AgentGraph";
import ErrorState from "src/components/error-state";
import { isSelectableExecutionNode } from "src/components/AgentGraph/nodeUtils";
import useResolvedExecution from "../../hooks/useResolvedExecution";
import { latestStepId } from "../../hooks/useResolvedExecution";
import {
  useAgentPlaygroundStoreShallow,
  useWorkflowRunStoreShallow,
} from "../../store";
import NodeOutputDetail from "./NodeOutputDetail";
import NodeOutputListView from "./NodeOutputListView";
import ResizablePanels from "src/components/resizablePanels/ResizablePanels";
import PanelErrorBoundary from "../../components/PanelErrorBoundary";

const MIN_PANEL_HEIGHT = 200;
const MAX_PANEL_HEIGHT = 600;

export default function RunAgentPanel({
  panelHeight,
  onResize,
  executionId,
  executionData,
  runRefused = false,
}) {
  const resizeRef = useRef(null);
  const [isResizing, setIsResizing] = useState(false);
  const isRunning = useWorkflowRunStoreShallow((s) => s.isRunning);
  const currentAgent = useAgentPlaygroundStoreShallow((s) => s.currentAgent);
  const [selectedNodeId, setSelectedNodeId] = useState(null);
  const {
    nodeExecutionId: selectedNodeExecutionId,
    resolvedExecutionId,
    resolvedRunStatus: owningRunStatus,
    listNodes,
  } = useResolvedExecution({ selectedNodeId, executionData, executionId });

  // Reset selected node when a new execution starts
  useEffect(() => {
    if (!executionId) {
      setSelectedNodeId(null);
    }
  }, [executionId]);

  // Auto-select: first executed node during run, last executed node on completion
  useEffect(() => {
    if (!listNodes.length || selectedNodeId) return;
    setSelectedNodeId(isRunning ? listNodes[0].id : latestStepId(listNodes));
  }, [listNodes, selectedNodeId, isRunning]);

  // Handle resize
  const handleMouseMove = useCallback(
    (e) => {
      if (!isResizing) return;
      const newHeight = window.innerHeight - e.clientY;
      const clampedHeight = Math.max(
        MIN_PANEL_HEIGHT,
        Math.min(MAX_PANEL_HEIGHT, newHeight),
      );
      onResize(clampedHeight);
    },
    [isResizing, onResize],
  );

  const handleMouseUp = useCallback(() => {
    setIsResizing(false);
  }, []);

  useEffect(() => {
    if (isResizing) {
      document.addEventListener("mousemove", handleMouseMove);
      document.addEventListener("mouseup", handleMouseUp);
      document.body.style.cursor = "row-resize";
      document.body.style.userSelect = "none";
    } else {
      document.removeEventListener("mousemove", handleMouseMove);
      document.removeEventListener("mouseup", handleMouseUp);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    }

    return () => {
      document.removeEventListener("mousemove", handleMouseMove);
      document.removeEventListener("mouseup", handleMouseUp);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    };
  }, [isResizing, handleMouseMove, handleMouseUp]);

  const handleResizeStart = (e) => {
    e.preventDefault();
    setIsResizing(true);
  };

  const handleGraphNodeClick = useCallback((_event, node) => {
    if (!isSelectableExecutionNode(node)) return;
    setSelectedNodeId(node.id);
  }, []);

  // A refused run read keeps the run's last data, which can still read as
  // running. The step pane then shows the error and leaves the step detail
  // unmounted, so the selected step is not read on a timer.
  const stepPane = runRefused ? (
    <ErrorState title="Failed to load execution details" sx={{ flex: 1 }} />
  ) : (
    <Box sx={{ display: "flex", height: "100%" }}>
      <NodeOutputListView
        currentAgent={currentAgent}
        nodes={listNodes}
        selectedNodeId={selectedNodeId}
        onNodeSelect={setSelectedNodeId}
      />
      <Box sx={{ flex: 1, minWidth: 0, overflow: "auto" }}>
        <NodeOutputDetail
          executionId={resolvedExecutionId}
          nodeExecutionId={selectedNodeExecutionId}
          runStatus={owningRunStatus}
        />
      </Box>
    </Box>
  );

  return (
    <Box
      sx={{
        position: "absolute",
        bottom: 0,
        left: 0,
        right: 0,
        height: panelHeight,
        bgcolor: "background.paper",
        borderTop: "1px solid",
        borderColor: "divider",
        display: "flex",
        flexDirection: "column",
        zIndex: 10,
      }}
    >
      {/* Resize handle */}
      <Box
        ref={resizeRef}
        onMouseDown={handleResizeStart}
        sx={{
          position: "absolute",
          top: 0,
          left: 0,
          right: 0,
          height: 4,
          cursor: "row-resize",
          zIndex: 1,
          "&:hover": {
            backgroundColor: "primary.main",
          },
          ...(isResizing && {
            backgroundColor: "primary.main",
          }),
        }}
      />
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
          <PanelErrorBoundary
            name="NodeOutputDetail"
            onRetry={() => setSelectedNodeId(null)}
          >
            {stepPane}
          </PanelErrorBoundary>
        }
      />
    </Box>
  );
}

RunAgentPanel.propTypes = {
  panelHeight: PropTypes.number.isRequired,
  onResize: PropTypes.func.isRequired,
  executionId: PropTypes.string,
  executionData: PropTypes.object,
  runRefused: PropTypes.bool,
};
