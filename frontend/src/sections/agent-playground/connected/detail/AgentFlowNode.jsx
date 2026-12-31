import PropTypes from "prop-types";
import React from "react";
import { Box, Stack, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { Handle, Position } from "@xyflow/react";
import Iconify from "src/components/iconify";
import { MONO } from "./format";
import { plural } from "./agentFlow";

const HIDDEN_HANDLE = {
  opacity: 0,
  width: 1,
  height: 1,
  minWidth: 0,
  minHeight: 0,
  border: "none",
  pointerEvents: "none",
};

const HANDLES = [
  { id: "top", type: "target", position: Position.Top },
  { id: "top-out", type: "source", position: Position.Top },
  { id: "bottom", type: "source", position: Position.Bottom },
  { id: "bottom-in", type: "target", position: Position.Bottom },
  { id: "right-out", type: "source", position: Position.Right },
  { id: "right-in", type: "target", position: Position.Right },
  { id: "left-out", type: "source", position: Position.Left },
  { id: "left-in", type: "target", position: Position.Left },
];

const handoffsLabel = (names) =>
  names.length ? `Hands off to ${names.join(", ")}` : "No hand-offs";

export function NodeIcon({ unit, index, isChain, accent }) {
  return (
    <Box
      aria-hidden="true"
      sx={{
        width: 26,
        height: 26,
        borderRadius: "6px",
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
        border: "1px solid",
        bgcolor: accent ? "status.discovery.bg" : "background.muted",
        borderColor: accent ? "status.discovery.border" : "divider",
        color: accent ? "status.discovery.fg" : "text.secondary",
      }}
    >
      {isChain ? (
        <Typography
          component="span"
          sx={{
            typography: "s3",
            fontWeight: 600,
            fontFamily: MONO,
            lineHeight: 1,
          }}
        >
          {index + 1}
        </Typography>
      ) : (
        <Iconify
          icon={unit.isEntry ? "solar:routing-2-linear" : "solar:cpu-linear"}
          width={13}
        />
      )}
    </Box>
  );
}

NodeIcon.propTypes = {
  unit: PropTypes.object.isRequired,
  index: PropTypes.number.isRequired,
  isChain: PropTypes.bool,
  accent: PropTypes.bool,
};

function EntryBadge({ children }) {
  return (
    <Box
      component="span"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        px: 0.75,
        height: 18,
        borderRadius: "4px",
        flexShrink: 0,
        bgcolor: "status.discovery.bg",
        border: "1px solid",
        borderColor: "status.discovery.border",
        typography: "s3",
        fontWeight: 500,
        color: "status.discovery.fg",
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </Box>
  );
}

EntryBadge.propTypes = { children: PropTypes.node };

function NodeMeta({ unit, isChain }) {
  const items = [];
  if (isChain) {
    items.push({
      key: "step",
      icon: null,
      text: unit.role,
      muted: false,
    });
  } else if (unit.isEntry && unit.role?.startsWith("Coordinator")) {
    items.push({
      key: "role",
      icon: null,
      text: "Coordinator",
      muted: false,
    });
  }
  if (unit.tools.length > 0) {
    items.push({
      key: "tools",
      icon: "solar:widget-linear",
      text: plural(unit.tools.length, "tool"),
      muted: false,
    });
  }
  if (!isChain && unit.transitions.length > 0) {
    items.push({
      key: "handoffs",
      icon: "solar:arrow-right-linear",
      text: plural(unit.transitions.length, "hand-off"),
      muted: false,
    });
  }
  if (!items.length) {
    items.push({
      key: "fallback",
      icon: null,
      text: unit.instructions ? "Agent" : "No prompt",
      muted: !unit.instructions,
    });
  }
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{ minWidth: 0, overflow: "hidden" }}
    >
      {items.slice(0, 2).map((item) => (
        <Stack
          key={item.key}
          direction="row"
          alignItems="center"
          spacing={0.5}
          sx={{
            minWidth: 0,
            color: item.muted ? "text.disabled" : "text.tertiary",
          }}
        >
          {item.icon && (
            <Iconify
              icon={item.icon}
              width={11}
              aria-hidden="true"
              sx={{ flexShrink: 0 }}
            />
          )}
          <Typography
            component="span"
            noWrap
            sx={{ typography: "s3", color: "inherit" }}
          >
            {item.text}
          </Typography>
        </Stack>
      ))}
    </Stack>
  );
}

NodeMeta.propTypes = {
  unit: PropTypes.object.isRequired,
  isChain: PropTypes.bool,
};

export default function AgentFlowNode({ data }) {
  const theme = useTheme();
  const {
    unit,
    index,
    isChain,
    selected,
    handoffNames,
    connectedHandles,
    highlightedHandles,
    onSelect,
  } = data;

  const portStyle = (handleId) => {
    if (!connectedHandles?.has(handleId)) return HIDDEN_HANDLE;
    const active = highlightedHandles?.has(handleId);
    const activeStroke =
      theme.palette.status?.discovery?.solid ?? theme.palette.primary.main;
    const idleStroke =
      theme.palette.border?.strong ?? theme.palette.text.disabled;
    return {
      width: 6,
      height: 6,
      minWidth: 0,
      minHeight: 0,
      borderRadius: "50%",
      backgroundColor: theme.palette.background.paper,
      border: `1.5px solid ${active ? activeStroke : idleStroke}`,
      pointerEvents: "none",
    };
  };

  return (
    <>
      {HANDLES.map((handle) => (
        <Handle
          key={handle.id}
          id={handle.id}
          type={handle.type}
          position={handle.position}
          isConnectable={false}
          style={portStyle(handle.id)}
        />
      ))}
      <Box
        component="button"
        type="button"
        data-testid="agent-flow-node"
        aria-pressed={selected}
        aria-label={`${unit.name}${unit.isEntry ? ", starts here" : ""}. ${handoffsLabel(handoffNames)}`}
        title={unit.name}
        onClick={() => onSelect(unit.key)}
        sx={{
          width: "100%",
          height: "100%",
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          gap: 0.75,
          px: 1.5,
          py: 1,
          m: 0,
          font: "inherit",
          textAlign: "left",
          cursor: "pointer",
          pointerEvents: "all",
          color: "text.primary",
          bgcolor: "background.paper",
          border: selected ? "1.5px solid" : "1px solid",
          borderColor: selected ? "status.discovery.solid" : "divider",
          outline: selected ? "2px solid" : "none",
          outlineColor: selected ? "status.discovery.border" : "transparent",
          borderRadius: "8px",
          transition: "border-color 140ms ease, background-color 140ms ease",
          "&:hover": {
            borderColor: selected ? "status.discovery.solid" : "border.hover",
            bgcolor: selected ? "background.paper" : "action.hover",
          },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: "2px",
          },
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ width: "100%", minWidth: 0 }}
        >
          <NodeIcon
            unit={unit}
            index={index}
            isChain={isChain}
            accent={selected || unit.isEntry}
          />
          <Typography
            component="span"
            noWrap
            sx={{
              flex: 1,
              minWidth: 0,
              typography: "s1",
              fontWeight: 600,
              color: "text.primary",
            }}
          >
            {unit.name}
          </Typography>
          {unit.isEntry && <EntryBadge>Starts here</EntryBadge>}
        </Stack>
        <Box sx={{ pl: "34px", minWidth: 0, width: "100%" }}>
          <NodeMeta unit={unit} isChain={isChain} />
        </Box>
      </Box>
    </>
  );
}

AgentFlowNode.propTypes = { data: PropTypes.object.isRequired };
