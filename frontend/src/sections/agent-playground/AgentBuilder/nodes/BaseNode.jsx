import React, { memo } from "react";
import { Handle, Position } from "@xyflow/react";
import { Box, Stack, Typography } from "@mui/material";
import SvgColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import PropTypes from "prop-types";
import NodeSelectionPopper from "../../components/NodeSelectionPopper";
import { NODE_TYPES, PORT_DIRECTION } from "../../utils/constants";
import { resolveNodeType, useNodeTypes } from "../../nodeKit/registry";
import useBaseNodeState from "./hooks/useBaseNodeState";
import useBaseNodeStyles from "./hooks/useBaseNodeStyles";
import useBaseNodeActions from "./hooks/useBaseNodeActions";
import EditableLabel from "./EditableLabel";
import StartIndicator from "./StartIndicator";
import { NodeAddButton, NodeDeleteButton, RunningBorder } from "./NodeChrome";
import "../agent-graph.css";

const handleBaseStyle = {
  width: 10,
  height: 10,
  background: "var(--bg-paper)",
};

const BaseNode = ({
  id,
  type,
  data,
  isConnectable,
  selected: _UI_SELECTED_NODE,
  content,
}) => {
  const { label, preview, ports } = data;
  const outputPort = ports?.find((p) => p.direction === PORT_DIRECTION.OUTPUT);
  const outputPortLabel = outputPort?.display_name;
  // Icon and colour come from the served template (palette and drawer too).
  const typeEntry = resolveNodeType(useNodeTypes(), type);
  const accessibleNodeLabel = label || typeEntry.title || type;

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

  const actions = useBaseNodeActions({ id, ...state });
  const {
    handleNodeClick,
    handleAddClick,
    handlePopperClose,
    handleNodeSelect,
    handleDeleteClick,
    popperOpen,
    addButtonRef,
  } = actions;

  return (
    <Box sx={{ position: "relative" }}>
      <Box onClick={handleNodeClick} sx={boxSx}>
        {/* Animated border for running state */}
        {isRunning && <RunningBorder color={theme.palette.green[500]} />}

        {/* Start indicator for nodes with no incoming edges */}
        {!hasIncomingEdge && (
          <StartIndicator
            isWorkflowRunning={isWorkflowRunning}
            isRunning={isRunning}
            isCompleted={isCompleted}
            isError={isError}
          />
        )}

        {/* Single input handle (left side) */}
        <Handle
          type="target"
          position={Position.Left}
          id="input"
          isConnectable={preview || isReadOnly ? false : isConnectable}
          style={{
            ...handleBaseStyle,
            border: `1px solid ${borderColor}`,
            left: -5,
            top: "50%",
          }}
        />

        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{
            flex: 1,
            minWidth: 0,
            width: 200,
            maxWidth: 200,
          }}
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
            {typeEntry.iconSrc ? (
              <SvgColor
                src={typeEntry.iconSrc}
                sx={{ width: 16, height: 16, bgcolor: typeEntry.color }}
              />
            ) : (
              <Iconify
                icon={typeEntry.icon}
                width={16}
                sx={{ color: typeEntry.color }}
              />
            )}
          </Box>
          <Typography
            typography="s2_1"
            fontWeight="fontWeightMedium"
            color="text.primary"
            noWrap
          >
            {label}
          </Typography>
          {!preview && !isWorkflowRunning && !isReadOnly && (
            <NodeDeleteButton
              label={accessibleNodeLabel}
              onClick={handleDeleteClick}
            />
          )}
        </Stack>

        {content && (
          <Box sx={{ width: 200, maxWidth: 200, mt: 0.75 }}>{content}</Box>
        )}

        {/* Single output handle (right side) */}
        <Handle
          type="source"
          position={Position.Right}
          id="output"
          isConnectable={preview || isReadOnly ? false : isConnectable}
          style={{
            ...handleBaseStyle,
            border: `1px solid ${borderColor}`,
            right: -5,
            top: "50%",
          }}
        />
      </Box>

      {/* Editable output label — outside clickable box (hidden for agent & conditional nodes) */}
      {outputPortLabel &&
        type !== NODE_TYPES.AGENT &&
        type !== NODE_TYPES.CONDITIONAL && (
          <EditableLabel
            nodeId={id}
            portId={outputPort?.id}
            label={outputPortLabel}
            preview={preview || isWorkflowRunning || isReadOnly}
            sx={{
              left: "100%",
              ml: 2,
              top: "50%",
            }}
          />
        )}

      {/* Add button — only shown when node has no outgoing edges */}
      {!preview && !isWorkflowRunning && !isReadOnly && !hasOutgoingEdge && (
        <NodeAddButton
          ref={addButtonRef}
          onClick={handleAddClick}
          right={
            outputPortLabel &&
            type !== NODE_TYPES.AGENT &&
            type !== NODE_TYPES.CONDITIONAL
              ? -140
              : -50
          }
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
};

BaseNode.propTypes = {
  id: PropTypes.string.isRequired,
  type: PropTypes.string.isRequired,
  data: PropTypes.shape({
    label: PropTypes.string,
    preview: PropTypes.bool,
    config: PropTypes.object,
    ports: PropTypes.array,
  }).isRequired,
  isConnectable: PropTypes.bool,
  selected: PropTypes.bool,
  content: PropTypes.node,
};

const MemoizedBaseNode = memo(BaseNode);
export default MemoizedBaseNode;
