// Read-only card for a node whose template is unknown or not editable: icon,
// name, the server's reason (as text) and Delete only. Its handles keep the
// node's existing edges drawn but take no new ones.
import React, { memo } from "react";
import PropTypes from "prop-types";
import { Handle, Position } from "@xyflow/react";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import useBaseNodeState from "../AgentBuilder/nodes/hooks/useBaseNodeState";
import useBaseNodeStyles from "../AgentBuilder/nodes/hooks/useBaseNodeStyles";
import useBaseNodeActions from "../AgentBuilder/nodes/hooks/useBaseNodeActions";
import { NodeDeleteButton } from "../AgentBuilder/nodes/NodeChrome";
import { outputPortsOf } from "./ports";
import { INPUT_HANDLE, OUTPUT_HANDLE, portHandleId } from "./constants";
import { UNAVAILABLE_ICON } from "./icons";

const hiddenHandle = { opacity: 0, width: 1, height: 1, minWidth: 0 };

function UnavailableNode({ id, data, entry }) {
  const { reason } = entry;
  const label = data?.label || entry.title;

  const state = useBaseNodeState({ id, data: data ?? {} });
  const { boxSx } = useBaseNodeStyles(state);
  const { handleDeleteClick } = useBaseNodeActions({ id, ...state });
  const canDelete =
    !data?.preview && !state.isWorkflowRunning && !state.isReadOnly;

  return (
    <Box sx={{ position: "relative" }} data-testid={`unavailable-node-${id}`}>
      <Box sx={{ ...boxSx, cursor: "default", alignItems: "flex-start" }}>
        <Handle
          type="target"
          position={Position.Left}
          id={INPUT_HANDLE}
          isConnectable={false}
          style={{ ...hiddenHandle, left: 0 }}
        />
        <Stack
          direction="row"
          spacing={1}
          alignItems="flex-start"
          sx={{ flex: 1, minWidth: 0, width: 200, maxWidth: 200 }}
        >
          <Iconify
            icon={UNAVAILABLE_ICON}
            width={16}
            sx={{ color: "text.secondary", mt: 0.25, flexShrink: 0 }}
          />
          <Stack sx={{ minWidth: 0, pr: canDelete ? 3 : 0 }}>
            <Typography
              typography="s2_1"
              fontWeight="fontWeightMedium"
              color="text.primary"
              noWrap
            >
              {label}
            </Typography>
            <Typography typography="s3" color="text.secondary">
              {reason}
            </Typography>
          </Stack>
          {canDelete && (
            <NodeDeleteButton label={label} onClick={handleDeleteClick} />
          )}
        </Stack>
        <Handle
          type="source"
          position={Position.Right}
          id={OUTPUT_HANDLE}
          isConnectable={false}
          style={{ ...hiddenHandle, right: 0 }}
        />
        {outputPortsOf(data?.ports).map((port) => (
          <Handle
            key={port.display_name}
            type="source"
            position={Position.Right}
            id={portHandleId(port.display_name)}
            isConnectable={false}
            style={{ ...hiddenHandle, right: 0 }}
          />
        ))}
      </Box>
    </Box>
  );
}

UnavailableNode.propTypes = {
  id: PropTypes.string.isRequired,
  data: PropTypes.object,
  // The registry entry GenericNode resolved (kind "unavailable").
  entry: PropTypes.shape({
    title: PropTypes.string,
    reason: PropTypes.string.isRequired,
  }).isRequired,
};

export default memo(UnavailableNode);
