import PropTypes from "prop-types";
import React, { useMemo, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import {
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import Iconify from "src/components/iconify";
import { MONO } from "./format";
import useClampOverflow from "./useClampOverflow";
import {
  FLOW_NODE_WIDTH,
  buildAgentFlow,
  edgeHandles,
  graphHeight,
  layoutAgentFlow,
  nodeHeightOf,
} from "./agentFlow";

const NODE_ORIGIN = [0.5, 0.5];
const FIT_VIEW_OPTIONS = { padding: 0.2, maxZoom: 1 };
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
  { id: "bottom", type: "source", position: Position.Bottom },
  { id: "right-out", type: "source", position: Position.Right },
  { id: "right-in", type: "target", position: Position.Right },
  { id: "left-out", type: "source", position: Position.Left },
  { id: "left-in", type: "target", position: Position.Left },
];

const handoffsLabel = (names) =>
  names.length ? `Hands off to ${names.join(", ")}` : "No hand-offs";

function Tag({ children }) {
  return (
    <Box
      component="span"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        alignSelf: "flex-start",
        px: 0.75,
        height: 20,
        borderRadius: "4px",
        bgcolor: "action.selected",
        typography: "s1",
        fontWeight: 500,
        color: "text.secondary",
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </Box>
  );
}

Tag.propTypes = { children: PropTypes.node };

function AgentFlowNode({ data }) {
  const { unit, selected, handoffNames, onSelect } = data;
  return (
    <>
      {HANDLES.map((handle) => (
        <Handle
          key={handle.id}
          id={handle.id}
          type={handle.type}
          position={handle.position}
          isConnectable={false}
          style={HIDDEN_HANDLE}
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
          gap: 0.5,
          px: 1.5,
          m: 0,
          font: "inherit",
          textAlign: "left",
          cursor: "pointer",
          color: "text.primary",
          bgcolor: selected ? "action.selected" : "background.paper",
          border: "1px solid",
          borderColor: selected ? "primary.main" : "divider",
          borderRadius: "6px",
          "&:hover": { bgcolor: selected ? "action.selected" : "action.hover" },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: "2px",
          },
        }}
      >
        <Typography
          component="span"
          noWrap
          sx={{
            display: "block",
            maxWidth: "100%",
            typography: "s1",
            fontWeight: 500,
          }}
        >
          {unit.name}
        </Typography>
        {unit.isEntry && <Tag>Starts here</Tag>}
      </Box>
    </>
  );
}

AgentFlowNode.propTypes = { data: PropTypes.object.isRequired };

const NODE_TYPES = { agent: AgentFlowNode };

function ZoomControls() {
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
      onClick: () => fitView({ ...FIT_VIEW_OPTIONS, duration: 300 }),
    },
  ];
  return (
    <Stack
      direction="row"
      sx={{
        position: "absolute",
        top: 8,
        right: 8,
        zIndex: 5,
        bgcolor: "background.paper",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "6px",
        overflow: "hidden",
      }}
    >
      {controls.map((control) => (
        <IconButton
          key={control.label}
          size="small"
          aria-label={control.label}
          title={control.label}
          onClick={control.onClick}
          sx={{
            p: 0.5,
            borderRadius: 0,
            color: "text.secondary",
            "& + &": { borderLeft: "1px solid", borderColor: "divider" },
          }}
        >
          <Iconify icon={control.icon} width={16} />
        </IconButton>
      ))}
    </Stack>
  );
}

function FlowGraph({ units, edges, selectedKey, nameByKey, onSelect }) {
  const theme = useTheme();
  const positions = useMemo(
    () => layoutAgentFlow(units, edges),
    [units, edges],
  );
  const nodes = useMemo(
    () =>
      units.map((unit) => ({
        id: unit.key,
        type: "agent",
        position: positions[unit.key],
        width: FLOW_NODE_WIDTH,
        height: nodeHeightOf(unit),
        draggable: false,
        connectable: false,
        selectable: false,
        focusable: false,
        data: {
          unit,
          selected: unit.key === selectedKey,
          handoffNames: unit.transitions.map((key) => nameByKey.get(key)),
          onSelect,
        },
      })),
    [units, positions, selectedKey, nameByKey, onSelect],
  );
  const flowEdges = useMemo(
    () =>
      edges.map((edge) => {
        const active =
          edge.source === selectedKey || edge.target === selectedKey;
        const color = active
          ? theme.palette.text.secondary
          : theme.palette.text.disabled;
        return {
          ...edge,
          ...edgeHandles(positions[edge.source], positions[edge.target]),
          type: "default",
          focusable: false,
          selectable: false,
          markerEnd: {
            type: MarkerType.ArrowClosed,
            color,
            width: 16,
            height: 16,
          },
          style: { stroke: color, strokeWidth: 1 },
        };
      }),
    [edges, positions, selectedKey, theme],
  );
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
      zoomOnScroll={false}
      zoomOnDoubleClick={false}
      preventScrolling={false}
      disableKeyboardA11y
      fitView
      fitViewOptions={FIT_VIEW_OPTIONS}
      minZoom={0.4}
      maxZoom={1.5}
      proOptions={PRO_OPTIONS}
    >
      <ZoomControls />
    </ReactFlow>
  );
}

FlowGraph.propTypes = {
  units: PropTypes.array.isRequired,
  edges: PropTypes.array.isRequired,
  selectedKey: PropTypes.string,
  nameByKey: PropTypes.instanceOf(Map).isRequired,
  onSelect: PropTypes.func.isRequired,
};

const Secondary = ({ children }) => (
  <Typography sx={{ typography: "s1", color: "text.secondary" }}>
    {children}
  </Typography>
);

Secondary.propTypes = { children: PropTypes.node };

function PromptValue({ text }) {
  const [open, setOpen] = useState(false);
  const [textRef, overflows] = useClampOverflow(text, open);
  if (!text) return <Secondary>No prompt found in the code</Secondary>;
  return (
    <>
      <Typography
        ref={textRef}
        data-testid="agent-flow-prompt"
        sx={{
          typography: "s1",
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
          ...(!open && { maxHeight: 72, overflow: "hidden" }),
        }}
      >
        {text}
      </Typography>
      {(open || overflows) && (
        <Button
          size="small"
          color="inherit"
          onClick={() => setOpen((v) => !v)}
          sx={{ minWidth: 0, px: 0.5, mt: 0.5 }}
        >
          {open ? "Show less" : "Show the whole prompt"}
        </Button>
      )}
    </>
  );
}

PromptValue.propTypes = { text: PropTypes.string };

function AgentDetails({ unit, nameByKey, onSelect }) {
  const rows = [
    {
      label: "Name",
      value: <Typography sx={{ typography: "s1" }}>{unit.name}</Typography>,
    },
    {
      label: "Role",
      value: <Typography sx={{ typography: "s1" }}>{unit.role}</Typography>,
    },
    { label: "Prompt", value: <PromptValue text={unit.instructions} /> },
    {
      label: "Tools",
      value: unit.tools.length ? (
        <Stack direction="row" flexWrap="wrap" useFlexGap gap={0.5}>
          {unit.tools.map((tool) => (
            <Box
              key={tool}
              sx={{
                px: 1,
                height: 24,
                display: "inline-flex",
                alignItems: "center",
                borderRadius: "4px",
                bgcolor: "action.selected",
              }}
            >
              <Typography
                sx={{
                  typography: "s1",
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
      ),
    },
    {
      label: "Hands off to",
      value: unit.transitions.length ? (
        <Stack direction="row" flexWrap="wrap" useFlexGap columnGap={1.5}>
          {unit.transitions.map((key) => (
            <Link
              key={key}
              component="button"
              type="button"
              underline="hover"
              onClick={() => onSelect(key)}
              sx={{ typography: "s1", fontWeight: 500, color: "text.link" }}
            >
              {nameByKey.get(key)}
            </Link>
          ))}
        </Stack>
      ) : (
        <Secondary>None</Secondary>
      ),
    },
  ];
  return (
    <Box
      component="dl"
      aria-label={`${unit.name} details`}
      data-testid="agent-flow-details"
      sx={{
        m: 0,
        p: 2,
        minWidth: 0,
        display: "grid",
        gridTemplateColumns: "96px minmax(0, 1fr)",
        columnGap: 2,
        rowGap: 1.5,
        alignContent: "start",
      }}
    >
      {rows.map((row) => (
        <React.Fragment key={row.label}>
          <Typography
            component="dt"
            noWrap
            sx={{ typography: "s1", color: "text.secondary" }}
          >
            {row.label}
          </Typography>
          <Box component="dd" sx={{ m: 0, minWidth: 0 }}>
            {row.value}
          </Box>
        </React.Fragment>
      ))}
    </Box>
  );
}

AgentDetails.propTypes = {
  unit: PropTypes.object.isRequired,
  nameByKey: PropTypes.instanceOf(Map).isRequired,
  onSelect: PropTypes.func.isRequired,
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
  const selected =
    flow.units.find((unit) => unit.key === selectedKey) ?? flow.units[0];
  if (!selected) return null;
  return (
    <Box
      component="section"
      aria-label="Agents"
      data-testid="agent-flow"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        sx={{
          px: 2,
          minHeight: 36,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography
          component="h3"
          noWrap
          sx={{ typography: "m3", fontWeight: 500 }}
        >
          {`Agents · ${flow.units.length}`}
        </Typography>
      </Stack>
      {flow.handoffsMissing && (
        <Typography
          data-testid="agent-flow-note"
          sx={{
            px: 2,
            py: 1,
            typography: "s1",
            color: "text.secondary",
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          Hand-offs between these agents weren&apos;t found in the code.
        </Typography>
      )}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "minmax(0, 1fr)",
            md: "minmax(0, 3fr) minmax(0, 2fr)",
          },
        }}
      >
        <Box
          data-testid="agent-flow-graph"
          sx={{
            position: "relative",
            height: graphHeight(flow.units.length),
            minWidth: 0,
            borderBottom: { xs: "1px solid", md: "none" },
            borderRight: { xs: "none", md: "1px solid" },
            borderColor: "divider",
          }}
        >
          <ReactFlowProvider>
            <FlowGraph
              units={flow.units}
              edges={flow.edges}
              selectedKey={selected.key}
              nameByKey={nameByKey}
              onSelect={setSelectedKey}
            />
          </ReactFlowProvider>
        </Box>
        <AgentDetails
          key={selected.key}
          unit={selected}
          nameByKey={nameByKey}
          onSelect={setSelectedKey}
        />
      </Box>
    </Box>
  );
}

AgentFlowSection.propTypes = {
  behaviour: PropTypes.array.isRequired,
  gaps: PropTypes.array,
};
