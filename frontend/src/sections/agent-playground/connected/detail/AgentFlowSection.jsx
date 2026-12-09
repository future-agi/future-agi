import PropTypes from "prop-types";
import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  Box,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import {
  Background,
  BackgroundVariant,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { Card, Pill } from "./bits";
import { MONO } from "./format";
import {
  FLOW_NODE_WIDTH,
  buildAgentFlow,
  edgeHandles,
  graphHeight,
  isBackEdge,
  layoutAgentFlow,
  nodeHeightOf,
} from "./agentFlow";

const NODE_ORIGIN = [0.5, 0.5];
const FIT_VIEW_OPTIONS = { padding: 0.16, maxZoom: 1.15 };
const PRO_OPTIONS = { hideAttribution: true };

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

const plural = (count, word) =>
  `${count} ${word}${count === 1 ? "" : "s"}`;

function NodeIcon({ unit, index, isChain, accent }) {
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
          width={14}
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
  } else if (unit.isEntry) {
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
              width={12}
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

function AgentFlowNode({ data }) {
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

const NODE_TYPES = { agent: AgentFlowNode };

function FitViewOnLayout({ layoutKey }) {
  const { fitView } = useReactFlow();
  const mounted = useRef(false);
  useEffect(() => {
    if (!mounted.current) {
      mounted.current = true;
      return undefined;
    }
    const id = window.requestAnimationFrame(() => {
      fitView({ ...FIT_VIEW_OPTIONS, duration: 240 });
    });
    return () => window.cancelAnimationFrame(id);
  }, [fitView, layoutKey]);
  return null;
}

FitViewOnLayout.propTypes = { layoutKey: PropTypes.string.isRequired };

function CanvasToolbar({ direction, onToggleDirection, onExpand, isFullscreen }) {
  const { zoomIn, zoomOut, fitView } = useReactFlow();
  const controls = [
    {
      label: "Zoom in",
      icon: "solar:add-linear",
      onClick: () => zoomIn({ duration: 200 }),
    },
    {
      label: "Zoom out",
      icon: "solar:minus-linear",
      onClick: () => zoomOut({ duration: 200 }),
    },
    {
      label: "Fit to view",
      icon: "solar:target-linear",
      onClick: () => fitView({ ...FIT_VIEW_OPTIONS, duration: 260 }),
    },
    {
      label:
        direction === "TB"
          ? "Switch to left-to-right layout"
          : "Switch to top-to-bottom layout",
      icon: "solar:sort-from-top-to-bottom-linear",
      rotate: direction === "LR",
      onClick: onToggleDirection,
    },
    ...(!isFullscreen && onExpand
      ? [
          {
            label: "Expand graph",
            icon: "solar:full-screen-linear",
            onClick: onExpand,
          },
        ]
      : []),
  ];
  return (
    <Stack
      direction="row"
      sx={{
        position: "absolute",
        bottom: 10,
        right: 10,
        zIndex: 5,
        bgcolor: "background.paper",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "6px",
        overflow: "hidden",
      }}
    >
      {controls.map((control) => (
        <CustomTooltip
          key={control.label}
          show
          arrow
          size="small"
          title={control.label}
        >
          <IconButton
            size="small"
            aria-label={control.label}
            onClick={control.onClick}
            sx={{
              p: 0.75,
              color: "text.secondary",
              "& + &": { borderLeft: "1px solid", borderColor: "divider" },
            }}
          >
            <Iconify
              icon={control.icon}
              width={15}
              sx={
                control.rotate
                  ? { transform: "rotate(-90deg)", transition: "transform 160ms" }
                  : undefined
              }
            />
          </IconButton>
        </CustomTooltip>
      ))}
    </Stack>
  );
}

CanvasToolbar.propTypes = {
  direction: PropTypes.oneOf(["TB", "LR"]).isRequired,
  onToggleDirection: PropTypes.func.isRequired,
  onExpand: PropTypes.func,
  isFullscreen: PropTypes.bool,
};

function FlowGraph({
  units,
  edges,
  isChain,
  direction,
  selectedKey,
  nameByKey,
  onSelect,
  onToggleDirection,
  onExpand,
  isFullscreen,
}) {
  const theme = useTheme();
  const positions = useMemo(
    () => layoutAgentFlow(units, edges, direction),
    [units, edges, direction],
  );

  const { flowEdges, handlesByNode, activeHandlesByNode } = useMemo(() => {
    const connected = new Map();
    const active = new Map();
    const addHandle = (map, nodeId, handleId) => {
      if (!map.has(nodeId)) map.set(nodeId, new Set());
      map.get(nodeId).add(handleId);
    };

    const built = edges.map((edge) => {
      const from = positions[edge.source];
      const to = positions[edge.target];
      const handles = edgeHandles(from, to, direction);
      const touched =
        edge.source === selectedKey || edge.target === selectedKey;
      const backward = isBackEdge(from, to, direction);
      const color = touched
        ? theme.palette.status?.discovery?.solid ?? theme.palette.primary.main
        : theme.palette.border?.strong ?? theme.palette.text.disabled;

      addHandle(connected, edge.source, handles.sourceHandle);
      addHandle(connected, edge.target, handles.targetHandle);
      if (touched) {
        addHandle(active, edge.source, handles.sourceHandle);
        addHandle(active, edge.target, handles.targetHandle);
      }

      return {
        ...edge,
        ...handles,
        type: "smoothstep",
        pathOptions: { borderRadius: 12 },
        zIndex: touched ? 2 : 0,
        focusable: false,
        selectable: false,
        markerEnd: {
          type: MarkerType.ArrowClosed,
          color,
          width: 12,
          height: 12,
        },
        style: {
          stroke: color,
          strokeWidth: touched ? 2 : 1.5,
          ...(backward ? { strokeDasharray: "5 4" } : {}),
        },
      };
    });

    return {
      flowEdges: built,
      handlesByNode: connected,
      activeHandlesByNode: active,
    };
  }, [edges, positions, direction, selectedKey, theme]);

  const nodes = useMemo(
    () =>
      units.map((unit, index) => ({
        id: unit.key,
        type: "agent",
        position: positions[unit.key],
        width: FLOW_NODE_WIDTH,
        height: nodeHeightOf(unit),
        draggable: false,
        connectable: false,
        selectable: false,
        focusable: false,
        zIndex: 3,
        data: {
          unit,
          index,
          isChain,
          selected: unit.key === selectedKey,
          handoffNames: unit.transitions.map((key) => nameByKey.get(key)),
          connectedHandles: handlesByNode.get(unit.key),
          highlightedHandles: activeHandlesByNode.get(unit.key),
          onSelect,
        },
      })),
    [
      units,
      positions,
      isChain,
      selectedKey,
      nameByKey,
      handlesByNode,
      activeHandlesByNode,
      onSelect,
    ],
  );

  const layoutKey = `${direction}:${units.map((u) => u.key).join(",")}:${edges.length}`;

  return (
    <ReactFlow
      nodes={nodes}
      edges={flowEdges}
      nodeTypes={NODE_TYPES}
      nodeOrigin={NODE_ORIGIN}
      nodesDraggable={false}
      nodesConnectable={false}
      nodesFocusable={false}
      edgesFocusable={false}
      elementsSelectable={false}
      onNodeClick={(_, node) => onSelect(node.id)}
      zoomOnScroll={false}
      zoomOnDoubleClick={false}
      preventScrolling={false}
      disableKeyboardA11y
      fitView
      fitViewOptions={FIT_VIEW_OPTIONS}
      minZoom={0.35}
      maxZoom={1.5}
      proOptions={PRO_OPTIONS}
    >
      <Background
        variant={BackgroundVariant.Dots}
        gap={18}
        size={1.25}
        color={theme.palette.divider}
      />
      <FitViewOnLayout layoutKey={layoutKey} />
      <CanvasToolbar
        direction={direction}
        onToggleDirection={onToggleDirection}
        onExpand={onExpand}
        isFullscreen={isFullscreen}
      />
    </ReactFlow>
  );
}

FlowGraph.propTypes = {
  units: PropTypes.array.isRequired,
  edges: PropTypes.array.isRequired,
  isChain: PropTypes.bool,
  direction: PropTypes.oneOf(["TB", "LR"]).isRequired,
  selectedKey: PropTypes.string,
  nameByKey: PropTypes.instanceOf(Map).isRequired,
  onSelect: PropTypes.func.isRequired,
  onToggleDirection: PropTypes.func.isRequired,
  onExpand: PropTypes.func,
  isFullscreen: PropTypes.bool,
};

const Secondary = ({ children }) => (
  <Typography sx={{ typography: "s1", color: "text.secondary" }}>
    {children}
  </Typography>
);

Secondary.propTypes = { children: PropTypes.node };

const SectionLabel = ({ children }) => (
  <Typography
    component="dt"
    noWrap
    sx={{
      typography: "s3",
      fontWeight: 500,
      color: "text.tertiary",
      mb: 0.5,
    }}
  >
    {children}
  </Typography>
);

SectionLabel.propTypes = { children: PropTypes.node };

const promptScrollSx = {
  maxHeight: 280,
  overflowY: "auto",
  scrollbarWidth: "thin",
  scrollbarColor: (theme) => `${theme.palette.text.disabled} transparent`,
  "&::-webkit-scrollbar": { width: 6 },
  "&::-webkit-scrollbar-track": { bgcolor: "transparent" },
  "&::-webkit-scrollbar-thumb": {
    bgcolor: "text.disabled",
    borderRadius: "3px",
  },
};

function PromptValue({ text, isFullscreen }) {
  if (!text) {
    return (
      <Box
        sx={{
          px: 1.5,
          py: 1,
          borderRadius: "6px",
          border: "1px dashed",
          borderColor: "divider",
          bgcolor: "background.subtle",
        }}
      >
        <Secondary>No prompt found in the code</Secondary>
      </Box>
    );
  }
  return (
    <Box
      sx={{
        px: 1.5,
        py: 1.25,
        borderRadius: "6px",
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.muted",
        ...promptScrollSx,
        ...(isFullscreen && { maxHeight: 420 }),
      }}
    >
      <Typography
        data-testid="agent-flow-prompt"
        sx={{
          typography: "s1",
          lineHeight: "20px",
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
          color: "text.primary",
        }}
      >
        {text}
      </Typography>
    </Box>
  );
}

PromptValue.propTypes = {
  text: PropTypes.string,
  isFullscreen: PropTypes.bool,
};

function InspectorHeader({ unit, index, total, isChain, onStep }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef(null);

  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current);
    },
    [],
  );

  const handleCopy = () => {
    if (!unit.instructions) return;
    navigator.clipboard?.writeText?.(unit.instructions)?.catch?.(() => {});
    setCopied(true);
    if (timer.current) clearTimeout(timer.current);
    timer.current = setTimeout(() => setCopied(false), 1800);
  };

  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      spacing={1}
      sx={{
        px: 2,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.subtle",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ minWidth: 0 }}
      >
        <NodeIcon unit={unit} index={index} isChain={isChain} accent />
        <Typography
          noWrap
          sx={{ typography: "s1", fontWeight: 600, color: "text.primary" }}
        >
          {unit.name}
        </Typography>
        <Pill>{`${index + 1} / ${total}`}</Pill>
      </Stack>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.25}
        sx={{ flexShrink: 0 }}
      >
        {unit.instructions && (
          <CustomTooltip
            show
            arrow
            size="small"
            title={copied ? "Copied prompt" : "Copy prompt"}
          >
            <IconButton
              size="small"
              aria-label="Copy prompt"
              onClick={handleCopy}
              sx={{ color: copied ? "status.success.fg" : "text.secondary" }}
            >
              <Iconify
                icon={copied ? "solar:check-read-linear" : "solar:copy-linear"}
                width={15}
              />
            </IconButton>
          </CustomTooltip>
        )}
        <CustomTooltip show arrow size="small" title="Previous agent">
          <IconButton
            size="small"
            aria-label="Previous agent"
            onClick={() => onStep(-1)}
            sx={{ color: "text.secondary" }}
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={15} />
          </IconButton>
        </CustomTooltip>
        <CustomTooltip show arrow size="small" title="Next agent">
          <IconButton
            size="small"
            aria-label="Next agent"
            onClick={() => onStep(1)}
            sx={{ color: "text.secondary" }}
          >
            <Iconify icon="solar:alt-arrow-right-linear" width={15} />
          </IconButton>
        </CustomTooltip>
      </Stack>
    </Stack>
  );
}

InspectorHeader.propTypes = {
  unit: PropTypes.object.isRequired,
  index: PropTypes.number.isRequired,
  total: PropTypes.number.isRequired,
  isChain: PropTypes.bool,
  onStep: PropTypes.func.isRequired,
};

function AgentDetails({
  unit,
  index,
  total,
  isChain,
  nameByKey,
  onSelect,
  onStep,
  isFullscreen,
}) {
  return (
    <Box
      sx={{
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.paper",
      }}
    >
      <InspectorHeader
        unit={unit}
        index={index}
        total={total}
        isChain={isChain}
        onStep={onStep}
      />
      <Box
        component="dl"
        aria-label={`${unit.name} details`}
        data-testid="agent-flow-details"
        sx={{
          m: 0,
          p: 2,
          minWidth: 0,
          display: "flex",
          flexDirection: "column",
          gap: 1.75,
        }}
      >
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1.35fr)",
            gap: 1.5,
          }}
        >
          <Box sx={{ minWidth: 0 }}>
            <SectionLabel>Name</SectionLabel>
            <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
              <Typography
                noWrap
                sx={{ typography: "s1", fontWeight: 500, color: "text.primary" }}
              >
                {unit.name}
              </Typography>
            </Box>
          </Box>
          <Box sx={{ minWidth: 0 }}>
            <SectionLabel>Role</SectionLabel>
            <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
              <Typography sx={{ typography: "s1", color: "text.primary" }}>
                {unit.role}
              </Typography>
            </Box>
          </Box>
        </Box>

        <Box sx={{ minWidth: 0 }}>
          <SectionLabel>Prompt</SectionLabel>
          <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
            <PromptValue text={unit.instructions} isFullscreen={isFullscreen} />
          </Box>
        </Box>

        <Box sx={{ minWidth: 0 }}>
          <SectionLabel>Tools</SectionLabel>
          <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
            {unit.tools.length ? (
              <Stack direction="row" flexWrap="wrap" useFlexGap gap={0.75}>
                {unit.tools.map((tool) => (
                  <Box
                    key={tool}
                    sx={{
                      px: 1,
                      height: 24,
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 0.5,
                      borderRadius: "4px",
                      bgcolor: "background.muted",
                      border: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Iconify
                      icon="solar:widget-linear"
                      width={12}
                      aria-hidden="true"
                      sx={{ color: "text.tertiary", flexShrink: 0 }}
                    />
                    <Typography
                      component="span"
                      sx={{
                        typography: "s2",
                        fontWeight: 500,
                        color: "text.secondary",
                        fontFamily: MONO,
                      }}
                    >
                      {tool}
                    </Typography>
                  </Box>
                ))}
              </Stack>
            ) : (
              <Secondary>None</Secondary>
            )}
          </Box>
        </Box>

        <Box sx={{ minWidth: 0 }}>
          <SectionLabel>Hands off to</SectionLabel>
          <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
            {unit.transitions.length ? (
              <Stack direction="row" flexWrap="wrap" useFlexGap gap={0.75}>
                {unit.transitions.map((key) => (
                  <Box
                    key={key}
                    component="button"
                    type="button"
                    onClick={() => onSelect(key)}
                    sx={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: 0.5,
                      px: 1,
                      py: 0.5,
                      m: 0,
                      font: "inherit",
                      cursor: "pointer",
                      borderRadius: "6px",
                      border: "1px solid",
                      borderColor: "divider",
                      bgcolor: "background.paper",
                      color: "text.link",
                      typography: "s1",
                      fontWeight: 500,
                      transition:
                        "border-color 140ms ease, background-color 140ms ease",
                      "&:hover": {
                        borderColor: "status.discovery.border",
                        bgcolor: "status.discovery.bg",
                      },
                      "&:focus-visible": {
                        outline: "2px solid",
                        outlineColor: "primary.main",
                        outlineOffset: "1px",
                      },
                    }}
                  >
                    <Iconify
                      icon="solar:arrow-right-linear"
                      width={13}
                      aria-hidden="true"
                      sx={{ flexShrink: 0 }}
                    />
                    <span>{nameByKey.get(key)}</span>
                  </Box>
                ))}
              </Stack>
            ) : (
              <Secondary>None</Secondary>
            )}
          </Box>
        </Box>
      </Box>
    </Box>
  );
}

AgentDetails.propTypes = {
  unit: PropTypes.object.isRequired,
  index: PropTypes.number.isRequired,
  total: PropTypes.number.isRequired,
  isChain: PropTypes.bool,
  nameByKey: PropTypes.instanceOf(Map).isRequired,
  onSelect: PropTypes.func.isRequired,
  onStep: PropTypes.func.isRequired,
  isFullscreen: PropTypes.bool,
};

function FlowSplitView({
  flow,
  selected,
  selectedIndex,
  nameByKey,
  direction,
  onSelect,
  onStep,
  onToggleDirection,
  onExpand,
  isFullscreen,
}) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: {
          xs: "minmax(0, 1fr)",
          md: isFullscreen
            ? "minmax(0, 1.5fr) minmax(0, 1fr)"
            : "minmax(0, 1.3fr) minmax(0, 1fr)",
        },
        ...(isFullscreen && { height: "100%", minHeight: 0 }),
      }}
    >
      <Box
        data-testid={isFullscreen ? "agent-flow-graph-fullscreen" : "agent-flow-graph"}
        sx={{
          position: "relative",
          minHeight: isFullscreen ? 420 : graphHeight(flow.units.length),
          height: isFullscreen ? "100%" : "auto",
          minWidth: 0,
          bgcolor: "background.neutral",
          borderBottom: { xs: "1px solid", md: "none" },
          borderRight: { xs: "none", md: "1px solid" },
          borderColor: "divider",
        }}
      >
        <ReactFlowProvider>
          <FlowGraph
            units={flow.units}
            edges={flow.edges}
            isChain={flow.isChain}
            direction={direction}
            selectedKey={selected.key}
            nameByKey={nameByKey}
            onSelect={onSelect}
            onToggleDirection={onToggleDirection}
            onExpand={onExpand}
            isFullscreen={isFullscreen}
          />
        </ReactFlowProvider>
      </Box>
      <Box sx={isFullscreen ? { overflowY: "auto", minHeight: 0 } : undefined}>
        <AgentDetails
          key={selected.key}
          unit={selected}
          index={selectedIndex}
          total={flow.units.length}
          isChain={flow.isChain}
          nameByKey={nameByKey}
          onSelect={onSelect}
          onStep={onStep}
          isFullscreen={isFullscreen}
        />
      </Box>
    </Box>
  );
}

FlowSplitView.propTypes = {
  flow: PropTypes.object.isRequired,
  selected: PropTypes.object.isRequired,
  selectedIndex: PropTypes.number.isRequired,
  nameByKey: PropTypes.instanceOf(Map).isRequired,
  direction: PropTypes.oneOf(["TB", "LR"]).isRequired,
  onSelect: PropTypes.func.isRequired,
  onStep: PropTypes.func.isRequired,
  onToggleDirection: PropTypes.func.isRequired,
  onExpand: PropTypes.func,
  isFullscreen: PropTypes.bool,
};

export default function AgentFlowSection({ behaviour, gaps }) {
  const flow = useMemo(
    () => buildAgentFlow(behaviour, gaps),
    [behaviour, gaps],
  );
  const nameByKey = useMemo(
    () => new Map(flow.units.map((unit) => [unit.key, unit.name])),
    [flow.units],
  );
  const [selectedKey, setSelectedKey] = useState(flow.units[0]?.key ?? null);
  const [direction, setDirection] = useState(() => (flow.isChain ? "LR" : "TB"));
  const [fullscreen, setFullscreen] = useState(false);

  const selectedIndex = Math.max(
    0,
    flow.units.findIndex((unit) => unit.key === selectedKey),
  );
  const selected = flow.units[selectedIndex] ?? flow.units[0];
  if (!selected) return null;

  const handleStep = (delta) => {
    const next =
      (selectedIndex + delta + flow.units.length) % flow.units.length;
    setSelectedKey(flow.units[next].key);
  };

  const handleToggleDirection = () =>
    setDirection((d) => (d === "TB" ? "LR" : "TB"));

  const modeLabel = flow.isChain ? "Prompt chain" : "Multi-agent";
  const summary = flow.isChain
    ? `Sequential · ${plural(flow.units.length, "step")}`
    : flow.edges.length > 0
      ? plural(flow.edges.length, "hand-off")
      : null;

  const headerTitle = (
    <Stack direction="row" alignItems="center" spacing={1}>
      <Box
        aria-hidden="true"
        sx={{
          width: 22,
          height: 22,
          borderRadius: "6px",
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          bgcolor: "status.discovery.bg",
          color: "status.discovery.fg",
          flexShrink: 0,
        }}
      >
        <Iconify
          icon={
            flow.isChain
              ? "solar:layers-linear"
              : "solar:branching-paths-up-linear"
          }
          width={13}
        />
      </Box>
      <Typography
        component="h3"
        noWrap
        sx={{ typography: "m3", fontWeight: 600, color: "text.primary" }}
      >
        {`Agents · ${flow.units.length}`}
      </Typography>
      <Pill tone="primary">{modeLabel}</Pill>
    </Stack>
  );

  return (
    <Box
      component="section"
      aria-label="Agents"
      data-testid="agent-flow"
    >
      <Card
        title={headerTitle}
        action={
          summary ? (
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.tertiary" }}
            >
              {summary}
            </Typography>
          ) : null
        }
      >
        {flow.handoffsMissing && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            data-testid="agent-flow-note"
            sx={{
              px: 2,
              py: 1,
              bgcolor: "background.subtle",
              borderBottom: "1px solid",
              borderColor: "divider",
              color: "text.secondary",
            }}
          >
            <Iconify
              icon="solar:info-circle-linear"
              width={15}
              aria-hidden="true"
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              Hand-offs between these agents weren&apos;t found in the code.
            </Typography>
          </Stack>
        )}
        <FlowSplitView
          flow={flow}
          selected={selected}
          selectedIndex={selectedIndex}
          nameByKey={nameByKey}
          direction={direction}
          onSelect={setSelectedKey}
          onStep={handleStep}
          onToggleDirection={handleToggleDirection}
          onExpand={() => setFullscreen(true)}
          isFullscreen={false}
        />
      </Card>

      {fullscreen && (
        <ClosableDialog
          open={fullscreen}
          onClose={() => setFullscreen(false)}
          maxWidth="xl"
          fullWidth
          closeLabel="Close graph"
          PaperProps={{ sx: { height: "80vh", overflow: "hidden" } }}
        >
          <DialogTitle
            sx={{
              py: 1.5,
              px: 2,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography sx={{ typography: "m1", fontWeight: 600 }}>
                {`Agents · ${flow.units.length}`}
              </Typography>
              <Pill tone="primary">{modeLabel}</Pill>
              {summary && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {summary}
                </Typography>
              )}
            </Stack>
          </DialogTitle>
          <DialogContent sx={{ p: 0, overflow: "hidden" }}>
            <FlowSplitView
              flow={flow}
              selected={selected}
              selectedIndex={selectedIndex}
              nameByKey={nameByKey}
              direction={direction}
              onSelect={setSelectedKey}
              onStep={handleStep}
              onToggleDirection={handleToggleDirection}
              isFullscreen
            />
          </DialogContent>
        </ClosableDialog>
      )}
    </Box>
  );
}

AgentFlowSection.propTypes = {
  behaviour: PropTypes.array.isRequired,
  gaps: PropTypes.array,
};
