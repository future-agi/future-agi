import PropTypes from "prop-types";
import React, { useEffect, useMemo, useRef } from "react";
import { IconButton, Stack } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import {
  Background,
  BackgroundVariant,
  MarkerType,
  ReactFlow,
  useReactFlow,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import AgentFlowNode from "./AgentFlowNode";
import {
  FLOW_NODE_WIDTH,
  edgeHandles,
  isBackEdge,
  layoutAgentFlow,
  nodeHeightOf,
} from "./agentFlow";

const NODE_TYPES = { agent: AgentFlowNode };

const NODE_ORIGIN = [0.5, 0.5];
const FIT_VIEW_OPTIONS = { padding: 0.16, maxZoom: 1.15 };
const PRO_OPTIONS = { hideAttribution: true };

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

export default function FlowGraph({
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
