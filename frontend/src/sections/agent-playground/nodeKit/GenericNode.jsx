// Canvas card of a template-driven node, built from BaseNode's parts. One
// target handle "input"; one source handle "output" (`single`) or one per
// output port, id "port:<display_name>" (`per_port`).
import React, { memo, useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import { Handle, Position, useUpdateNodeInternals } from "@xyflow/react";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import useBaseNodeState from "../AgentBuilder/nodes/hooks/useBaseNodeState";
import useBaseNodeStyles from "../AgentBuilder/nodes/hooks/useBaseNodeStyles";
import useBaseNodeActions from "../AgentBuilder/nodes/hooks/useBaseNodeActions";
import StartIndicator from "../AgentBuilder/nodes/StartIndicator";
import EditableLabel from "../AgentBuilder/nodes/EditableLabel";
import {
  NodeAddButton,
  NodeDeleteButton,
  RunningBorder,
} from "../AgentBuilder/nodes/NodeChrome";
import NodeSelectionPopper from "../components/NodeSelectionPopper";
import UnavailableNode from "./UnavailableNode";
import { NODE_KINDS, resolveNodeType, useNodeTypes } from "./registry";
import useLoadNodeTemplates from "./useLoadNodeTemplates";
import { outputPortsOf, portLabel } from "./ports";
import {
  INPUT_HANDLE,
  OUTPUT_HANDLE,
  OUTPUT_HANDLES,
  portHandleId,
} from "./constants";
import "../AgentBuilder/agent-graph.css";

const handleBaseStyle = {
  width: 10,
  height: 10,
  background: "var(--bg-paper)",
};

function GenericNodeCard({ id, data, isConnectable, entry }) {
  const { label, preview } = data;
  const outputs = useMemo(() => outputPortsOf(data.ports), [data.ports]);
  const perPort =
    entry.presentation?.output_handles === OUTPUT_HANDLES.PER_PORT;
  // Derived outputs of a single-handle node are listed read-only.
  const listsOutputs = !perPort && entry.derivesPorts && outputs.length > 0;
  const stacked = perPort || listsOutputs;
  // Renaming a port is only possible when the server does not derive it.
  const renamablePort =
    !perPort && !entry.derivesPorts && outputs.length === 1 ? outputs[0] : null;

  const state = useBaseNodeState({ id, data });
  const {
    hasIncomingEdge,
    hasOutgoingEdge,
    isRunning,
    isCompleted,
    isError,
    isWorkflowRunning,
    isReadOnly,
  } = state;
  const { boxSx, borderColor, theme } = useBaseNodeStyles(state);
  const {
    handleNodeClick,
    handleAddClick,
    handlePopperClose,
    handleNodeSelect,
    handleDeleteClick,
    popperOpen,
    addButtonRef,
  } = useBaseNodeActions({ id, ...state });

  // New handles only take edges after React Flow re-measures the node.
  const updateNodeInternals = useUpdateNodeInternals();
  const handleKey = perPort
    ? outputs.map((p) => p.display_name).join("\n")
    : OUTPUT_HANDLE;
  useEffect(() => {
    updateNodeInternals(id);
  }, [id, handleKey, updateNodeInternals]);

  const connectable = preview || isReadOnly ? false : isConnectable;
  const handleStyle = {
    ...handleBaseStyle,
    border: `1px solid ${borderColor}`,
  };
  const nodeLabel = label || entry.title;

  return (
    <Box sx={{ position: "relative" }} data-testid={`generic-node-${id}`}>
      <Box
        onClick={handleNodeClick}
        sx={{
          ...boxSx,
          ...(stacked && { flexDirection: "column", alignItems: "stretch" }),
        }}
      >
        {isRunning && <RunningBorder color={theme.palette.green[500]} />}
        {!hasIncomingEdge && (
          <StartIndicator
            isWorkflowRunning={isWorkflowRunning}
            isRunning={isRunning}
            isCompleted={isCompleted}
            isError={isError}
          />
        )}

        <Handle
          type="target"
          position={Position.Left}
          id={INPUT_HANDLE}
          isConnectable={connectable}
          style={{ ...handleStyle, left: -5, top: stacked ? 20 : "50%" }}
        />

        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ flex: 1, minWidth: 0, width: 200, maxWidth: 200 }}
        >
          <Box
            sx={{
              width: 20,
              height: 20,
              borderRadius: "4px",
              border: "1px solid",
              borderColor: "divider",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              flexShrink: 0,
            }}
          >
            <Iconify icon={entry.icon} width={16} sx={{ color: entry.color }} />
          </Box>
          <Typography
            typography="s2_1"
            fontWeight="fontWeightMedium"
            color="text.primary"
            noWrap
          >
            {nodeLabel}
          </Typography>
          {!preview && !isWorkflowRunning && !isReadOnly && (
            <NodeDeleteButton
              label={nodeLabel}
              onClick={handleDeleteClick}
              top={stacked ? 20 : "50%"}
            />
          )}
        </Stack>

        {perPort ? (
          <Stack sx={{ mt: 1 }} spacing={0.5} data-testid="generic-node-ports">
            {outputs.map((port) => (
              <Box
                key={port.display_name}
                sx={{
                  position: "relative",
                  borderTop: "1px solid",
                  borderColor: "divider",
                  pt: 0.5,
                  pr: 1,
                }}
              >
                <Typography
                  typography="s3"
                  color="text.secondary"
                  noWrap
                  sx={{ display: "block", textAlign: "right" }}
                >
                  {portLabel(port, entry.presentation?.port_label)}
                </Typography>
                <Handle
                  type="source"
                  position={Position.Right}
                  id={portHandleId(port.display_name)}
                  isConnectable={connectable}
                  style={{ ...handleStyle, right: -18, top: "60%" }}
                />
              </Box>
            ))}
          </Stack>
        ) : (
          <>
            {listsOutputs && (
              // Derived outputs are read by name downstream; one handle.
              <Stack
                sx={{ mt: 1, borderTop: "1px solid", borderColor: "divider" }}
                spacing={0.25}
                data-testid="generic-node-outputs"
              >
                {outputs.map((port) => (
                  <Typography
                    key={port.display_name}
                    typography="s3"
                    color="text.secondary"
                    noWrap
                    sx={{ pt: 0.25 }}
                  >
                    {portLabel(port, entry.presentation?.port_label)}
                  </Typography>
                ))}
              </Stack>
            )}
            <Handle
              type="source"
              position={Position.Right}
              id={OUTPUT_HANDLE}
              isConnectable={connectable}
              style={{ ...handleStyle, right: -5, top: stacked ? 20 : "50%" }}
            />
          </>
        )}
      </Box>

      {renamablePort && (
        <EditableLabel
          nodeId={id}
          portId={renamablePort.id}
          label={renamablePort.display_name}
          preview={preview || isWorkflowRunning || isReadOnly}
          sx={{ left: "100%", ml: 2, top: "50%" }}
        />
      )}

      {!perPort &&
        !preview &&
        !isWorkflowRunning &&
        !isReadOnly &&
        !hasOutgoingEdge && (
          <NodeAddButton
            ref={addButtonRef}
            onClick={handleAddClick}
            right={renamablePort ? -140 : -50}
            dimmed={isWorkflowRunning}
          />
        )}

      {!preview && (
        <NodeSelectionPopper
          open={popperOpen}
          anchorEl={addButtonRef.current}
          onClose={handlePopperClose}
          onNodeSelect={handleNodeSelect}
        />
      )}
    </Box>
  );
}

GenericNodeCard.propTypes = {
  id: PropTypes.string.isRequired,
  data: PropTypes.object.isRequired,
  isConnectable: PropTypes.bool,
  entry: PropTypes.object.isRequired,
};

/**
 * React Flow node for every template-driven type. Unknown or disabled
 * templates render the read-only "Unavailable" card.
 */
function GenericNode({ id, type, data, isConnectable }) {
  useLoadNodeTemplates();
  const types = useNodeTypes();
  const entry = resolveNodeType(types, type);
  if (entry.kind === NODE_KINDS.UNAVAILABLE) {
    return <UnavailableNode id={id} data={data} entry={entry} />;
  }
  return (
    <GenericNodeCard
      id={id}
      data={data ?? {}}
      isConnectable={isConnectable}
      entry={entry}
    />
  );
}

GenericNode.propTypes = {
  id: PropTypes.string.isRequired,
  type: PropTypes.string,
  data: PropTypes.object.isRequired,
  isConnectable: PropTypes.bool,
  selected: PropTypes.bool,
};

export default memo(GenericNode);
