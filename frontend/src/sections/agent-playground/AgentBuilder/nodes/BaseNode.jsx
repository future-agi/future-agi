import React, { memo } from "react";
import { Handle, Position } from "@xyflow/react";
import { Box, IconButton, Stack, Typography, ButtonBase } from "@mui/material";
import SvgColor from "src/components/svg-color";
import CustomTooltip from "src/components/tooltip";
import PropTypes from "prop-types";
import NodeSelectionPopper from "../../components/NodeSelectionPopper";
import {
  NODE_TYPE_CONFIG,
  NODE_TYPES,
  PORT_DIRECTION,
} from "../../utils/constants";
import useBaseNodeState from "./hooks/useBaseNodeState";
import useBaseNodeStyles from "./hooks/useBaseNodeStyles";
import useBaseNodeActions from "./hooks/useBaseNodeActions";
import EditableLabel from "./EditableLabel";
import StartIndicator from "./StartIndicator";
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
  const typeConfig = NODE_TYPE_CONFIG[type] ?? {};
  const iconColor = typeConfig.color ?? "status.warning.fg";
  const accessibleNodeLabel = label || typeConfig.title || type;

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
        {isRunning && (
          <svg
            width="100%"
            height="100%"
            style={{
              position: "absolute",
              top: 0,
              left: 0,
              pointerEvents: "none",
            }}
          >
            <rect
              x="0.75"
              y="0.75"
              width="calc(100% - 1.5px)"
              height="calc(100% - 1.5px)"
              rx="4"
              fill="none"
              stroke={theme.palette.green[500]}
              strokeWidth="1.5"
              strokeDasharray="8 4"
              strokeDashoffset="0"
              style={{
                animation: "dash-around 2s linear infinite",
              }}
            />
          </svg>
        )}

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
            <SvgColor
              src={typeConfig.iconSrc ?? "/assets/icons/ic_chat_single.svg"}
              sx={{
                width: 14,
                height: 14,
                bgcolor: iconColor,
              }}
            />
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
            <CustomTooltip
              show
              title="Delete node"
              size="small"
              arrow
              placement="bottom"
            >
              <Box
                component="span"
                sx={{
                  position: "absolute",
                  right: 4,
                  top: "50%",
                  transform: "translateY(-50%)",
                  display: "inline-flex",
                }}
              >
                <IconButton
                  className="node-delete-btn"
                  aria-label={`Delete canvas node: ${accessibleNodeLabel}`}
                  sx={{
                    color: "status.danger.fg",
                    bgcolor: "background.paper",
                    border: "1px solid",
                    borderColor: "status.danger.solid",
                    p: 0.5,
                    "&:hover": {
                      bgcolor: "status.danger.bg",
                    },
                  }}
                  onClick={handleDeleteClick}
                >
                  <SvgColor
                    src="/assets/icons/ic_delete.svg"
                    sx={{
                      width: 14,
                      height: 14,
                    }}
                  />
                </IconButton>
              </Box>
            </CustomTooltip>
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
        <ButtonBase
          component="div"
          ref={addButtonRef}
          onClick={handleAddClick}
          sx={{
            position: "absolute",
            right:
              outputPortLabel &&
              type !== NODE_TYPES.AGENT &&
              type !== NODE_TYPES.CONDITIONAL
                ? -140
                : -50,
            top: "50%",
            transform: "translateY(-50%)",
            width: 24,
            height: 24,
            borderRadius: "50%",
            border: "1px solid",
            borderColor: "status.info.solid",
            backgroundColor: "background.paper",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            transition: "all 0.2s",
            "&:hover": {
              borderColor: "status.info.solid",
              borderStyle: "solid",
              bgcolor: "action.hover",
            },
            opacity: isWorkflowRunning ? 0.6 : 1,
            pointerEvents: isWorkflowRunning ? "none" : "auto",
            zIndex: 30,
          }}
        >
          <SvgColor
            src="/assets/icons/ic_add.svg"
            sx={{
              width: 18,
              height: 18,
              bgcolor: "status.info.solid",
            }}
          />
        </ButtonBase>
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
