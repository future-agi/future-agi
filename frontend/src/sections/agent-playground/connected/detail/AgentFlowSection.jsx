import PropTypes from "prop-types";
import React, { useMemo, useState } from "react";
import {
  Box,
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
} from "@mui/material";
import { ReactFlowProvider } from "@xyflow/react";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { Card, Pill } from "./bits";
import FlowGraph from "./AgentFlowCanvas";
import AgentDetails from "./AgentFlowInspector";
import { buildAgentFlow, graphHeight, plural } from "./agentFlow";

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
  toolFlags,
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
        data-testid={
          isFullscreen ? "agent-flow-graph-fullscreen" : "agent-flow-graph"
        }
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
          toolFlags={toolFlags}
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
  toolFlags: PropTypes.object,
};

function flowNoteOf(flow) {
  if (flow.units.length > 1 && !flow.hasEntry) {
    if (flow.handoffsMissing) {
      return "Entry point and hand-offs between these agents weren't found in the code.";
    }
    return "No coordinator or entry point was found in the code for these agents.";
  }
  if (flow.handoffsMissing) {
    return "Hand-offs between these agents weren't found in the code.";
  }
  return null;
}

export default function AgentFlowSection({
  behaviour,
  gaps,
  flowEntry,
  toolFlags,
}) {
  const flow = useMemo(
    () => buildAgentFlow(behaviour, gaps, flowEntry),
    [behaviour, gaps, flowEntry],
  );
  const nameByKey = useMemo(
    () => new Map(flow.units.map((unit) => [unit.key, unit.name])),
    [flow.units],
  );
  const [selectedKey, setSelectedKey] = useState(
    () =>
      flow.units.find((unit) => unit.isEntry)?.key ??
      flow.units[0]?.key ??
      null,
  );
  const [direction, setDirection] = useState(() =>
    flow.isChain ? "LR" : "TB",
  );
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

  const flowNote = flowNoteOf(flow);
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
          width={12}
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
    <Box component="section" aria-label="Agents" data-testid="agent-flow">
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
        {flowNote && (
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
              width={14}
              aria-hidden="true"
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              {flowNote}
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
          toolFlags={toolFlags}
        />
      </Card>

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
            toolFlags={toolFlags}
          />
        </DialogContent>
      </ClosableDialog>
    </Box>
  );
}

AgentFlowSection.propTypes = {
  behaviour: PropTypes.array.isRequired,
  gaps: PropTypes.array,
  flowEntry: PropTypes.string,
  toolFlags: PropTypes.object,
};
