/* eslint-disable no-restricted-syntax -- ds: data colours (span-type encodings) */
import { isIncompleteCost, monetaryCostLabel } from "./common";
import { isFilterableAgentNode } from "./graphFilterUtils";
/**
 * AgentGraph — Aggregate agent DAG visualization
 *
 * Horizontal (LR) layout showing span type nodes with edges.
 *   - Nodes show: icon, name, span count
 *   - Hover tooltip: type, span count, avg latency, tokens, errors, error rate
 *   - Edges: thickness scaled by transition count, labels for high-count transitions
 *   - Start/Stop sentinel nodes as circles
 */
import React, { useMemo, useState, useEffect } from "react";
import PropTypes from "prop-types";
import {
  Box,
  CircularProgress,
  IconButton,
  Typography,
  useTheme,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { visuallyHidden } from "@mui/utils";
import {
  ReactFlow,
  ReactFlowProvider,
  useNodesInitialized,
  useNodesState,
  useEdgesState,
  useReactFlow,
  Handle,
  Position,
  MarkerType,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import Dagre from "@dagrejs/dagre";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import {
  action as actionPalette,
  error as errorPalette,
  success,
} from "src/theme/palette";
import FullscreenGraphDialog from "./FullscreenGraphDialog";
import ObservedOrderEdge from "./ObservedOrderEdge";
import {
  measuredPlacementGeometry,
  withObservedOrderLabelPlacements,
} from "./observedOrderLabelLayout";
import {
  AGENT_NODE_HEIGHT,
  AGENT_NODE_WIDTH,
  NODE_ORIGIN,
  SENTINEL_HEIGHT,
  SENTINEL_WIDTH,
  boxTopLeft,
  layoutBoxTopLeft,
  layoutNodesep,
  layoutRanksep,
} from "./agentGraphLayout";
import {
  AGGREGATION_POLLING_PAUSED_MESSAGE,
  GRAPH_LOADING_MESSAGE,
} from "src/utils/queryReadState";

// ---------------------------------------------------------------------------
// Diff-overlay status (set by buildGraphDiff for the error-feed split view)
// ---------------------------------------------------------------------------
const DIFF_STATUS = {
  FAIL_ONLY: "fail-only",
  PASS_ONLY: "pass-only",
  PASS_ONLY_GHOST: "pass-only-ghost",
  MATCHED_REGRESSED: "matched-regressed",
  MATCHED: "matched",
};

// Amber regression accent — not a 1:1 palette token yet, kept local.
const DIFF_REGRESSED_COLOR = "#F5A623";

// `_isFailurePoint` is the headline and takes priority over diff status.
const getDiffOverlay = (diffStatus, isFailurePoint) => {
  if (isFailurePoint) {
    return { ringColor: errorPalette.main, badge: "✕", label: "Failed" };
  }
  switch (diffStatus) {
    case DIFF_STATUS.FAIL_ONLY:
      return { ringColor: errorPalette.main, badge: "+", label: null };
    case DIFF_STATUS.PASS_ONLY:
      return { ringColor: success.main, badge: "+", label: null };
    case DIFF_STATUS.PASS_ONLY_GHOST:
      return { ringColor: success.main, badge: "−", label: "Missing" };
    case DIFF_STATUS.MATCHED_REGRESSED:
      return { ringColor: DIFF_REGRESSED_COLOR, badge: "Δ", label: null };
    default:
      return { ringColor: null, badge: null, label: null };
  }
};

// ---------------------------------------------------------------------------
// Node type → color + icon
// ---------------------------------------------------------------------------
const TYPE_COLORS = {
  agent: { text: "#7857FC", icon: "solar:bot-linear", label: "Agent" },
  llm: { text: "#2563eb", icon: "solar:brain-linear", label: "LLM" },
  generation: {
    text: "#2563eb",
    icon: "solar:brain-linear",
    label: "Generation",
  },
  tool: { text: "#16a34a", icon: "solar:toolbox-linear", label: "Tool" },
  retriever: {
    text: "#0d9488",
    icon: "solar:magnifier-linear",
    label: "Retriever",
  },
  chain: { text: "#c026d3", icon: "solar:link-linear", label: "Chain" },
  embedding: {
    text: "#ea580c",
    icon: "solar:graph-linear",
    label: "Embedding",
  },
  guardrail: {
    text: "#dc2626",
    icon: "solar:shield-check-linear",
    label: "Guardrail",
  },
  aggregate: {
    text: "#71717a",
    icon: "solar:menu-dots-linear",
    label: "Aggregate",
  },
  unknown: {
    text: "#6b7280",
    icon: "solar:question-circle-linear",
    label: "Unknown",
  },
  start: { text: "#16a34a", icon: "solar:play-circle-linear", label: "Start" },
  end: { text: "#dc2626", icon: "solar:stop-circle-linear", label: "Stop" },
};

// Derive bg (alpha 0.08) and border (alpha 0.24) from the text color at runtime
const getColor = (type) => {
  const c = TYPE_COLORS[type] || TYPE_COLORS.unknown;
  return { ...c, bg: alpha(c.text, 0.08), border: alpha(c.text, 0.24) };
};

// Format milliseconds nicely
const fmtMs = (ms) => {
  if (ms == null || ms <= 0) return null;
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
};

// ---------------------------------------------------------------------------
// Collapsed graphs — the producer caps the visible nodes at graph_node_limit
// and folds the rest into one "Other nodes" node (is_aggregate, member_count).
// The limit is a cap, not the number of nodes drawn.
// ---------------------------------------------------------------------------
const isCount = (value, min) => Number.isInteger(value) && value >= min;

export const collapsedGraphNotice = (data) => {
  if (data?.graph_collapsed !== true) return null;
  const limit = data.graph_node_limit;
  const omitted = data.omitted_node_count;
  if (!isCount(limit, 1) || !isCount(omitted, 1)) {
    return 'This graph is incomplete. Some nodes are grouped into "Other nodes".';
  }
  // The limit already counts the "Other nodes" node itself.
  const omittedText =
    omitted === 1 ? "1 more node" : `${omitted.toLocaleString()} more nodes`;
  return (
    `This graph is incomplete. It is limited to ${limit.toLocaleString()} ` +
    `nodes, including "Other nodes", which groups ${omittedText}.`
  );
};

// Count chip on the folded node, kept outside the truncated name label so the
// number is never cut off. Screen readers get the full description from the
// hidden text; the visible number is hidden from them.
export const AggregateMemberCount = ({ data }) => {
  if (data?.is_aggregate !== true || !isCount(data.member_count, 1)) {
    return null;
  }
  const count = data.member_count;
  const noun = count === 1 ? "node" : "nodes";
  const description = `${count.toLocaleString()} ${noun} grouped here`;
  return (
    <Box
      component="span"
      sx={{
        position: "relative",
        flexShrink: 0,
        px: 0.5,
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "divider",
        color: "text.secondary",
        fontSize: 11,
        fontWeight: 600,
        lineHeight: 1.2,
      }}
    >
      <span aria-hidden="true">{count.toLocaleString()}</span>
      <Box component="span" sx={visuallyHidden}>
        {description}
      </Box>
    </Box>
  );
};

AggregateMemberCount.propTypes = { data: PropTypes.object };

// ---------------------------------------------------------------------------
// Custom node — shows icon + name + span count, rich tooltip on hover
// ---------------------------------------------------------------------------
const handleStyle = {
  background: "transparent",
  border: "none",
  width: 1,
  height: 1,
};

export const AgentNode = ({ data }) => {
  const color = getColor(data.type);
  const isSentinel = data.type === "start" || data.type === "end";
  const isFilterable = isFilterableAgentNode(data);
  const isStart = data.type === "start";
  const isEnd = data.type === "end";
  const isVertical = data._direction === "TB";
  const errorRate =
    data.span_count > 0 && data.error_count > 0
      ? ((data.error_count / data.span_count) * 100).toFixed(1)
      : null;
  // Dim nodes that don't match the active filter
  const isDimmed = data._hasMatch === false;

  // ── Optional diff overlay (used by the error-feed Split-with-working view).
  // The Observe Tracing view never sets `_diffStatus` / `_isFailurePoint` so
  // this is fully inert there.
  //   "fail-only"          → extra step in failing trace          (red, "+")
  //   "pass-only"          → step missing from failing            (green, "+")
  //   "pass-only-ghost"    → missing step ghosted INTO failing    (green dash, "−")
  //   "matched-regressed"  → same step both sides, but failing has
  //                          errors / much slower                 (amber, "Δ")
  //   "matched" / unset    → no overlay
  //
  // `_isFailurePoint` is the actual failure marker — it takes visual priority
  // over diff status (a failed node is the headline, not a diff cue).
  const diffStatus = data._diffStatus;
  const isFailurePoint = !!data._isFailurePoint;
  const isGhost = diffStatus === DIFF_STATUS.PASS_ONLY_GHOST;

  const {
    ringColor: diffRingColor,
    badge: diffBadge,
    label: diffBadgeLabel,
  } = getDiffOverlay(diffStatus, isFailurePoint);

  // Tooltip: name, duration/tokens side-by-side, cost, eval bars, annotations
  const evals = data.evals || [];
  const annotations = data.annotations || [];
  // Dedupe evals by name, average their scores
  const evalMap = {};
  evals.forEach((e) => {
    const name = e.eval_name || e.eval_config_id || "eval";
    const score =
      e.score ?? (e.result === true ? 100 : e.result === false ? 0 : null);
    if (score == null) return;
    if (!evalMap[name]) evalMap[name] = { name, total: 0, count: 0 };
    evalMap[name].total += score;
    evalMap[name].count += 1;
  });
  const evalSummary = Object.values(evalMap).map((e) => ({
    name: e.name,
    score: e.total / e.count,
  }));
  const lowEvals = evalSummary.filter((e) => e.score < 50);

  const tooltipContent = !isSentinel ? (
    <Box sx={{ minWidth: 200, maxWidth: 260 }}>
      {/* Header: icon + name */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          px: 1.25,
          py: 0.75,
          borderBottom: "1px solid rgba(255,255,255,0.1)",
        }}
      >
        <Iconify icon={color.icon} width={13} color={color.border} />
        <Typography sx={{ fontWeight: 600, fontSize: 11, color: "#fff" }}>
          {data.name}
        </Typography>
      </Box>

      {/* Metrics: Duration | Total Tokens */}
      <Box sx={{ display: "flex", gap: 2, px: 1.25, pt: 0.75 }}>
        <Box>
          <Typography
            sx={{
              fontSize: 11,
              color: "rgba(255,255,255,0.5)",
              fontWeight: 500,
            }}
          >
            Duration
          </Typography>
          <Typography sx={{ fontSize: 11, color: "#fff", fontWeight: 600 }}>
            {fmtMs(data.avg_latency_ms) || "0ms"}
          </Typography>
        </Box>
        <Box>
          <Typography
            sx={{
              fontSize: 11,
              color: "rgba(255,255,255,0.5)",
              fontWeight: 500,
            }}
          >
            Total Tokens
          </Typography>
          <Typography sx={{ fontSize: 11, color: "#fff", fontWeight: 600 }}>
            {data.total_tokens > 0
              ? `${data.total_tokens.toLocaleString()} tok`
              : "—"}
          </Typography>
        </Box>
      </Box>

      {/* Cost */}
      {(data.cost_coverage || data.total_cost > 0 || data.avg_cost > 0) && (
        <Box sx={{ px: 1.25, pt: 0.25 }}>
          <Typography
            sx={{
              fontSize: 11,
              color: "rgba(255,255,255,0.5)",
              fontWeight: 500,
            }}
          >
            Estimated LLM cost
          </Typography>
          <Typography sx={{ fontSize: 11, color: "#fff", fontWeight: 600 }}>
            {monetaryCostLabel(
              (data.total_cost || data.avg_cost || 0).toFixed(4),
              data.cost_coverage,
            )}
          </Typography>
        </Box>
      )}

      {/* Spans count */}
      {data.span_count > 1 && (
        <Box sx={{ px: 1.25, pt: 0.25 }}>
          <Typography
            sx={{
              fontSize: 11,
              color: "rgba(255,255,255,0.5)",
              fontWeight: 500,
            }}
          >
            Runs
          </Typography>
          <Typography sx={{ fontSize: 11, color: "#fff", fontWeight: 600 }}>
            {data.span_count}
          </Typography>
        </Box>
      )}

      {/* Errors */}
      {data.error_count > 0 && (
        <Box sx={{ px: 1.25, pt: 0.25 }}>
          <Typography
            sx={{
              fontSize: 11,
              color: "rgba(255,255,255,0.5)",
              fontWeight: 500,
            }}
          >
            Errors
          </Typography>
          <Typography sx={{ fontSize: 11, color: "#f87171", fontWeight: 600 }}>
            {data.error_count} {errorRate && `(${errorRate}%)`}
          </Typography>
        </Box>
      )}

      {/* Evals — all evals with progress bars */}
      {evalSummary.length > 0 && (
        <Box
          sx={{
            px: 1.25,
            pt: 0.75,
            pb: 0.5,
            borderTop: "1px solid rgba(255,255,255,0.1)",
            mt: 0.5,
          }}
        >
          <Typography
            sx={{
              fontSize: 11,
              color: "rgba(255,255,255,0.5)",
              fontWeight: 500,
              mb: 0.5,
            }}
          >
            {lowEvals.length > 0 ? "Low performance evals" : "Evals"}
          </Typography>
          {(lowEvals.length > 0 ? lowEvals : evalSummary)
            .slice(0, 4)
            .map((ev) => (
              <Box key={ev.name} sx={{ mb: 0.5 }}>
                <Box
                  sx={{
                    display: "flex",
                    justifyContent: "space-between",
                    mb: 0.15,
                  }}
                >
                  <Typography sx={{ fontSize: 11, color: "#fff" }}>
                    {ev.name}
                  </Typography>
                  <Typography
                    sx={{ fontSize: 11, color: "#fff", fontWeight: 600 }}
                  >
                    {Math.round(ev.score)}%
                  </Typography>
                </Box>
                <Box
                  sx={{
                    height: 4,
                    borderRadius: 2,
                    bgcolor: "rgba(255,255,255,0.15)",
                    overflow: "hidden",
                  }}
                >
                  <Box
                    sx={{
                      height: "100%",
                      width: `${Math.min(100, Math.max(0, ev.score))}%`,
                      borderRadius: 2,
                      bgcolor:
                        ev.score < 25
                          ? "#ef4444"
                          : ev.score < 50
                            ? "#f59e0b"
                            : "#22c55e",
                    }}
                  />
                </Box>
              </Box>
            ))}
        </Box>
      )}

      {/* Annotations */}
      {annotations.length > 0 && (
        <Box
          sx={{
            px: 1.25,
            pt: 0.5,
            pb: 0.5,
            borderTop: "1px solid rgba(255,255,255,0.1)",
            mt: evalSummary.length > 0 ? 0 : 0.5,
          }}
        >
          <Typography
            sx={{
              fontSize: 11,
              color: "rgba(255,255,255,0.5)",
              fontWeight: 500,
              mb: 0.25,
            }}
          >
            Annotations ({annotations.length})
          </Typography>
          {annotations.slice(0, 3).map((ann, i) => (
            <Box
              key={i}
              sx={{
                display: "flex",
                justifyContent: "space-between",
                py: 0.15,
              }}
            >
              <Typography sx={{ fontSize: 11, color: "#fff" }}>
                {ann.label_name ||
                  ann.annotation_label_name ||
                  `Annotation ${i + 1}`}
              </Typography>
              <Typography sx={{ fontSize: 11, color: "#fff", fontWeight: 600 }}>
                {ann.score != null ? `${ann.score}` : ann.value || "—"}
              </Typography>
            </Box>
          ))}
          {annotations.length > 3 && (
            <Typography
              sx={{ fontSize: 11, color: "rgba(255,255,255,0.4)", mt: 0.25 }}
            >
              +{annotations.length - 3} more
            </Typography>
          )}
        </Box>
      )}

      <Box sx={{ pb: 0.25 }} />
    </Box>
  ) : null;

  return (
    <>
      {/* Handles — direction-aware */}
      {!isStart && (
        <Handle
          type="target"
          position={isVertical ? Position.Top : Position.Left}
          style={handleStyle}
        />
      )}
      {!isEnd && (
        <Handle
          type="source"
          position={isVertical ? Position.Bottom : Position.Right}
          style={handleStyle}
        />
      )}

      <CustomTooltip
        show={!isSentinel}
        type="black"
        size="small"
        placement="top"
        title={tooltipContent}
      >
        <Box
          sx={{
            position: "relative",
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            px: isSentinel ? 1 : 1.25,
            py: isSentinel ? 0.25 : 0.5,
            borderRadius: isSentinel ? "20px" : "8px",
            // Ghosts get a dashed border so they read as "what could have been"
            // at a glance, even before the user notices the badge.
            border: isSentinel
              ? "1.5px solid"
              : isGhost
                ? "2px dashed"
                : "2px solid",
            borderColor: diffRingColor ?? color.border,
            // Failure point gets a soft red wash so the failed node is the
            // most visible thing in the graph.
            bgcolor: isSentinel
              ? "transparent"
              : isFailurePoint
                ? "status.danger.bg"
                : "background.paper",
            boxShadow: () => {
              if (!diffRingColor) return "none";
              // Outer halo so the diff status reads at a glance even when
              // the graph is zoomed out. Failure points get a stronger halo.
              const haloAlpha = isFailurePoint ? 0.35 : 0.22;
              const haloRadius = isFailurePoint ? 4 : 3;
              const halo = `0 0 0 ${haloRadius}px ${alpha(diffRingColor, haloAlpha)}`;
              return halo;
            },
            minWidth: isSentinel ? 44 : 80,
            justifyContent: isSentinel ? "center" : "flex-start",
            cursor: isFilterable ? "pointer" : "default",
            // Ghosts read as semi-transparent without losing the badge.
            opacity: isGhost ? 0.6 : isDimmed ? 0.3 : 1,
            transition: "all 150ms ease",
            "&:hover": isFilterable
              ? {
                  boxShadow: `0 0 0 2px ${diffRingColor ?? color.border}`,
                  opacity: 1,
                }
              : {},
          }}
        >
          {/* Diff badge (top-right) — only rendered when this node was tagged
              by the error-feed diff helper. Pure decoration; doesn't affect
              the node's layout dimensions. Failure points and ghosts get a
              text label alongside the symbol so the meaning is unambiguous. */}
          {diffBadge && (
            <Box
              sx={{
                position: "absolute",
                top: -8,
                right: -6,
                minWidth: 16,
                height: 16,
                px: diffBadgeLabel ? 0.65 : 0.5,
                gap: diffBadgeLabel ? 0.3 : 0,
                borderRadius: "8px",
                bgcolor: diffRingColor,
                color: (theme) => theme.palette.common.white,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                fontSize: 11,
                fontWeight: 600,
                lineHeight: 1,
                fontFamily: "ui-monospace, SFMono-Regular, monospace",
                letterSpacing: "0.02em",
                textTransform: "none",
                pointerEvents: "none",
                whiteSpace: "nowrap",
              }}
            >
              <span>{diffBadge}</span>
              {diffBadgeLabel && <span>{diffBadgeLabel}</span>}
            </Box>
          )}
          <Iconify
            icon={color.icon}
            width={isSentinel ? 12 : 14}
            color={color.text}
          />
          <Box sx={{ overflow: "hidden" }}>
            <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
              <Typography
                noWrap
                sx={{
                  fontWeight: 600,
                  fontSize: isSentinel ? 10 : 12,
                  color: color.text,
                  lineHeight: 1.2,
                  maxWidth: 100,
                }}
              >
                {data.name}
              </Typography>
              <AggregateMemberCount data={data} />
            </Box>
            {/* Show span count directly on the node for non-sentinel */}
            {!isSentinel && data.span_count > 0 && (
              <Typography
                sx={{ fontSize: 11, color: "text.disabled", lineHeight: 1 }}
              >
                {data.span_count.toLocaleString()}{" "}
                {data.span_count === 1 ? "span" : "spans"}
              </Typography>
            )}
          </Box>
        </Box>
      </CustomTooltip>
    </>
  );
};

AgentNode.propTypes = { data: PropTypes.object };

const nodeTypes = { agentNode: AgentNode };

// "As it ran" layer (TH-11549): observed sibling order drawn above the
// topology edges. Topology edges keep the built-in "default" type.
const edgeTypes = { observedOrder: ObservedOrderEdge };

// ---------------------------------------------------------------------------
// Dagre layout — direction-aware (LR for trace list, TB for trace detail)
// ---------------------------------------------------------------------------

// Stop closes the drawing; its edges record no relation between spans. If
// they took part in the layout, a leaf's distance to its parent and to Stop
// would cost the same, so dagre sank leaf siblings onto the row above Stop
// while siblings with nested work stayed one level below the parent:
// parallel steps landed on different levels and read as a sequence
// (TH-4321). Lay out the recorded graph alone, then put Stop one level past
// its deepest node. Node and sentinel sizes and the rank spacing live in
// agentGraphLayout.ts, which the observed-order arcs are sized against.

const isStopNode = (node) => node.data?.type === "end";

// layoutGraph returns node centers, so React Flow must center each node on
// its position: AgentGraph passes NODE_ORIGIN (agentGraphLayout.ts) as
// nodeOrigin. It is a module-level constant, so React Flow gets a stable
// reference, and the label pass reads positions with the same origin.

// Read rankdir the way dagre does: case-insensitive, LR/RL lay ranks along
// x, BT/RL reverse the rank axis, anything else is top-to-bottom.
const rankAxis = (direction) => {
  const dir = String(direction).toLowerCase();
  return {
    horizontal: dir === "lr" || dir === "rl",
    reversed: dir === "bt" || dir === "rl",
  };
};

const placeStop = (g, laidOutIds, direction, ranksep) => {
  if (!laidOutIds.length) return { x: 0, y: 0 };
  const boxes = laidOutIds.map((id) => g.node(id));
  const min = (pick) => Math.min(...boxes.map(pick));
  const max = (pick) => Math.max(...boxes.map(pick));
  const { horizontal, reversed } = rankAxis(direction);
  const [main, mainSize, stopSize, cross, crossSize] = horizontal
    ? ["x", "width", SENTINEL_WIDTH, "y", "height"]
    : ["y", "height", SENTINEL_HEIGHT, "x", "width"];
  const stopMain = reversed
    ? min((b) => b[main] - b[mainSize] / 2) - ranksep - stopSize / 2
    : max((b) => b[main] + b[mainSize] / 2) + ranksep + stopSize / 2;
  const stopCross =
    (min((b) => b[cross] - b[crossSize] / 2) +
      max((b) => b[cross] + b[crossSize] / 2)) /
    2;
  return { [main]: stopMain, [cross]: stopCross };
};

// A row means "runs after everything above it", so each node sits on the
// first row after its deepest recorded parent. dagre's default ranker only
// minimises total edge length, and whenever two rows cost the same it may
// push a node down next to an unrelated deeper branch (for example when
// every ChatOpenAI call is grouped into one node with parents on two
// levels). Called on dagre's internal graph after its acyclic pass, so a
// topological order exists; `minlen` already includes dagre's own spacing.
const rankAtEarliestLevel = (g) => {
  Dagre.graphlib.alg.topsort(g).forEach((v) => {
    g.node(v).rank = g
      .inEdges(v)
      .reduce(
        (rank, edge) =>
          Math.max(rank, g.node(edge.v).rank + g.edge(edge).minlen),
        0,
      );
  });
};

const layoutGraph = (nodes, edges, direction = "LR") => {
  const ranksep = layoutRanksep(direction);
  const g = new Dagre.graphlib.Graph().setDefaultEdgeLabel(() => ({}));
  g.setGraph({
    rankdir: direction,
    ranksep,
    nodesep: layoutNodesep(direction),
    ranker: rankAtEarliestLevel,
  });

  const stopIds = new Set(nodes.filter(isStopNode).map((node) => node.id));
  const laidOutIds = [];
  nodes.forEach((node) => {
    if (stopIds.has(node.id)) return;
    const isSentinel = node.data?.type === "start";
    g.setNode(node.id, {
      width: isSentinel ? SENTINEL_WIDTH : AGENT_NODE_WIDTH,
      height: isSentinel ? SENTINEL_HEIGHT : AGENT_NODE_HEIGHT,
    });
    laidOutIds.push(node.id);
  });
  edges.forEach((edge) => {
    if (stopIds.has(edge.source) || stopIds.has(edge.target)) return;
    g.setEdge(edge.source, edge.target);
  });

  Dagre.layout(g);
  const stop = placeStop(g, laidOutIds, direction, ranksep);

  // Positions are dagre's box centers, used as they are: React Flow centers
  // each node on its position (NODE_ORIGIN). Nodes render 80-144 px wide
  // depending on the label, so no fixed size can turn a center into the
  // top-left corner of every node; Start and Stop would sit off the axis.
  return nodes.map((node) => {
    const center = stopIds.has(node.id) ? stop : g.node(node.id);
    return {
      ...node,
      position: { x: center.x, y: center.y },
    };
  });
};

// ---------------------------------------------------------------------------
// Build React Flow nodes + edges from API data
// ---------------------------------------------------------------------------
const NODE_METRICS = [
  "span_count",
  "avg_latency_ms",
  "total_tokens",
  "total_cost",
  "error_count",
];
const EDGE_METRICS = [
  "transition_count",
  "avg_latency_ms",
  "total_tokens",
  "total_cost",
  "error_count",
];

const assertFiniteMetric = (record, key, label) => {
  if (!Number.isFinite(record?.[key]) || record[key] < 0) {
    throw new Error(`${label} is missing canonical ${key}`);
  }
};

const assertTraceCount = (record, label) => {
  if (
    record?.trace_count_exact !== undefined &&
    typeof record.trace_count_exact !== "boolean"
  ) {
    throw new Error(`${label} has malformed trace_count_exact`);
  }
  if (record?.trace_count === null) {
    if (record.trace_count_exact !== false) {
      throw new Error(`${label} has an inexact trace_count without disclosure`);
    }
    return;
  }
  assertFiniteMetric(record, "trace_count", label);
};

const assertCanonicalGraph = (graphData) => {
  if (!graphData || typeof graphData !== "object") {
    throw new Error("Agent Graph data is missing");
  }
  if (!Array.isArray(graphData.nodes) || !Array.isArray(graphData.edges)) {
    throw new Error("Agent Graph data is missing nodes or edges");
  }

  graphData.nodes.forEach((node, index) => {
    const label = `Agent Graph node #${index}`;
    if (
      typeof node?.id !== "string" ||
      !node.id ||
      typeof node.name !== "string" ||
      !node.name ||
      typeof node.type !== "string" ||
      !node.type
    ) {
      throw new Error(`${label} is malformed`);
    }
    NODE_METRICS.forEach((key) => assertFiniteMetric(node, key, label));
    assertTraceCount(node, label);
  });

  graphData.edges.forEach((edge, index) => {
    const label = `Agent Graph edge #${index}`;
    if (
      typeof edge?.source !== "string" ||
      !edge.source ||
      typeof edge.target !== "string" ||
      !edge.target ||
      typeof edge.is_self_loop !== "boolean"
    ) {
      throw new Error(`${label} is malformed`);
    }
    EDGE_METRICS.forEach((key) => assertFiniteMetric(edge, key, label));
    assertTraceCount(edge, label);
  });
};

// Observed-order edges (TH-11549) carry no latency, token or cost metrics, so
// they are validated here rather than through assertCanonicalGraph.
const assertObservedOrderEdges = (observedOrderEdges, nodeIdSet) => {
  if (!Array.isArray(observedOrderEdges)) {
    throw new Error("Agent Graph observed-order edges must be an array");
  }
  observedOrderEdges.forEach((edge, index) => {
    if (
      typeof edge?.source !== "string" ||
      !edge.source ||
      typeof edge.target !== "string" ||
      !edge.target ||
      typeof edge.is_self_loop !== "boolean" ||
      edge.is_self_loop !== (edge.source === edge.target) ||
      !Number.isInteger(edge.transition_count) ||
      edge.transition_count < 1
    ) {
      throw new Error(`Agent Graph observed-order edge #${index} is malformed`);
    }
    if (!nodeIdSet.has(edge.source) || !nodeIdSet.has(edge.target)) {
      throw new Error(
        `Agent Graph observed-order edge references an unknown node: ${edge.source}->${edge.target}`,
      );
    }
  });
};

export const buildFlowData = (
  graphData,
  direction = "LR",
  theme = null,
  observedOrderEdges = undefined,
) => {
  assertCanonicalGraph(graphData);
  if (!graphData.nodes.length) return { nodes: [], edges: [] };

  const nodeIdSet = new Set(graphData.nodes.map((n) => n.id));
  if (nodeIdSet.size !== graphData.nodes.length) {
    throw new Error("Agent Graph contains duplicate node ids");
  }

  // Agent Graph renders the producer's canonical aggregate projection.
  // Agent Path consumes the separately recorded `path_edges` projection.
  // Substituting one for the other changes the meaning of both views.
  const graphEdges = graphData.edges;
  graphEdges.forEach((edge) => {
    if (!nodeIdSet.has(edge.source) || !nodeIdSet.has(edge.target)) {
      throw new Error(
        `Agent Graph edge references an unknown node: ${edge.source}->${edge.target}`,
      );
    }
  });

  if (observedOrderEdges !== undefined) {
    assertObservedOrderEdges(observedOrderEdges, nodeIdSet);
  }
  const showObserved = Array.isArray(observedOrderEdges);
  const dimOpacity =
    theme?.palette?.action?.disabledOpacity ?? actionPalette.disabledOpacity;

  const flowNodes = graphData.nodes.map((node) => ({
    id: node.id,
    type: "agentNode",
    data: {
      ...node,
      _direction: direction,
    },
    position: { x: 0, y: 0 },
    connectable: false,
  }));

  // Find max transition count for scaling edge thickness
  const maxTransitions = Math.max(
    1,
    ...graphEdges.map((edge) => edge.transition_count),
  );

  const flowEdges = graphEdges.map((edge, idx) => {
    const count = edge.transition_count;
    // Scale thickness: 0.75px min, 2px max — subtle, not overpowering
    const thickness = 0.75 + (count / maxTransitions) * 1.25;

    const edgeColor = theme ? theme.palette.text.disabled : "#94a3b8";
    const strokeColor = theme ? theme.palette.divider : "#cbd5e1";
    const labelBgColor = theme ? theme.palette.background.paper : "#ffffff";

    // Synthetic "skipped path" edges from the error-feed diff helper
    // override the regular styling: dashed red stroke + a SKIPPED PATH
    // pill so the divergence is unmistakable. Inert in the Observe view.
    if (edge._skipped) {
      const skippedColor = errorPalette.main;
      return {
        id: `e-skipped-${idx}`,
        source: edge.source,
        target: edge.target,
        type: "default",
        animated: false,
        markerEnd: {
          type: MarkerType.ArrowClosed,
          color: skippedColor,
          width: 10,
          height: 10,
        },
        style: {
          stroke: skippedColor,
          strokeWidth: 1.6,
          strokeDasharray: "6 4",
        },
        label: "SKIPPED PATH",
        labelStyle: {
          fontSize: 11,
          fill: "#fff",
          fontWeight: 600,
          letterSpacing: 0,
        },
        labelBgStyle: { fill: skippedColor, fillOpacity: 0.95 },
        labelBgPadding: [5, 3],
        labelBgBorderRadius: 4,
        zIndex: 5,
      };
    }

    return {
      id: `e-${idx}`,
      source: edge.source,
      target: edge.target,
      type: "default",
      animated: edge.is_self_loop,
      markerEnd: {
        type: MarkerType.ArrowClosed,
        color: edgeColor,
        width: 8,
        height: 8,
      },
      style: {
        stroke: strokeColor,
        strokeWidth: Math.round(thickness * 10) / 10,
        ...(showObserved && { opacity: dimOpacity }),
      },
      // Show transition count on edges with > 1 transition
      ...((count > 1 || isIncompleteCost(edge.cost_coverage)) && {
        label: isIncompleteCost(edge.cost_coverage)
          ? `×${count} · ${monetaryCostLabel(null, edge.cost_coverage)}`
          : `×${count}`,
        labelStyle: {
          fontSize: 11,
          fill: edgeColor,
          fontWeight: 500,
          ...(showObserved && { opacity: dimOpacity }),
        },
        labelBgStyle: {
          fill: labelBgColor,
          fillOpacity: 0.9,
          ...(showObserved && { opacity: dimOpacity }),
        },
        labelBgPadding: [3, 2],
      }),
    };
  });

  // dagre lays out the topology edges only; the observed layer is appended
  // afterwards so node positions are identical in both views.
  const layoutNodes = layoutGraph(flowNodes, flowEdges, direction);

  const observedColor = theme ? theme.palette.text.primary : undefined;
  const observedFlowEdges = showObserved
    ? observedOrderEdges.map((edge, idx) => ({
        id: `oe-${idx}`,
        source: edge.source,
        target: edge.target,
        type: "observedOrder",
        animated: false,
        zIndex: 4,
        markerEnd: {
          type: MarkerType.ArrowClosed,
          color: observedColor,
          width: 10,
          height: 10,
        },
        style: { stroke: observedColor, strokeWidth: 1.5 },
        data: {
          transition_count: edge.transition_count,
          is_self_loop: edge.is_self_loop,
        },
      }))
    : [];

  return { nodes: layoutNodes, edges: [...flowEdges, ...observedFlowEdges] };
};

// ---------------------------------------------------------------------------
// Zoom controls — top-right, appear on hover
// ---------------------------------------------------------------------------
const ZoomControls = ({ isFullscreen, onToggleFullscreen }) => {
  const { zoomIn, zoomOut, fitView } = useReactFlow();
  const btnSx = {
    p: 0.5,
    borderRadius: 0,
    borderRight: "1px solid",
    borderRightColor: "divider",
    "&:last-child": { borderRight: "none" },
    color: "text.secondary",
  };
  return (
    <Box
      sx={{
        position: "absolute",
        top: 8,
        right: 8,
        zIndex: 10,
        display: "flex",
        bgcolor: "background.paper",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "6px",
        overflow: "hidden",
      }}
    >
      <IconButton
        size="small"
        onClick={() => zoomIn({ duration: 200 })}
        sx={btnSx}
      >
        <Iconify icon="solar:add-linear" width={13} />
      </IconButton>
      <IconButton
        size="small"
        onClick={() => zoomOut({ duration: 200 })}
        sx={btnSx}
      >
        <Iconify icon="solar:minus-linear" width={13} />
      </IconButton>
      <IconButton
        size="small"
        onClick={() => fitView({ duration: 300, padding: 0.3 })}
        sx={btnSx}
      >
        <Iconify icon="solar:target-linear" width={13} />
      </IconButton>
      <IconButton
        size="small"
        title={isFullscreen ? "Exit fullscreen" : "Fullscreen"}
        onClick={onToggleFullscreen}
        sx={btnSx}
      >
        <Iconify
          icon={
            isFullscreen
              ? "solar:quit-full-screen-linear"
              : "solar:full-screen-linear"
          }
          width={13}
        />
      </IconButton>
    </Box>
  );
};

ZoomControls.propTypes = {
  isFullscreen: PropTypes.bool,
  onToggleFullscreen: PropTypes.func,
};

// ---------------------------------------------------------------------------
// AgentGraph component
// ---------------------------------------------------------------------------
// Optional "As it ran" layer (TH-11549). An array (even an empty one) dims
// the topology edges and draws these on top; undefined renders as before.
const observedOrderEdgesPropType = PropTypes.arrayOf(
  PropTypes.shape({
    source: PropTypes.string.isRequired,
    target: PropTypes.string.isRequired,
    transition_count: PropTypes.number.isRequired,
    trace_count: PropTypes.number,
    is_self_loop: PropTypes.bool.isRequired,
    ordering_basis: PropTypes.string,
  }),
);

const EMPTY_FLOW = { nodes: [], edges: [] };

const sameValues = (a, b) => {
  if (a === b) return true;
  if (!a || !b) return false;
  const keys = Object.keys(a);
  return (
    keys.length === Object.keys(b).length &&
    keys.every((key) => Object.is(a[key], b[key]))
  );
};

// Whether the nodes state already holds these laid-out nodes: the same ids,
// types, positions and data, in the same order. Switching the "As it ran"
// layer rebuilds the flow but moves no node, so the nodes state is kept, and
// with it the sizes React Flow measured: the chips are then placed once,
// against the drawn boxes, instead of again against the layout boxes.
const holdsLaidOutNodes = (current, next) =>
  current.length === next.length &&
  current.every((node, index) => {
    const other = next[index];
    return (
      node.id === other.id &&
      node.type === other.type &&
      node.connectable === other.connectable &&
      node.position?.x === other.position?.x &&
      node.position?.y === other.position?.y &&
      sameValues(node.data, other.data)
    );
  });

const AgentGraphInner = ({
  data,
  isLoading,
  isError,
  refusal,
  pollingPaused,
  direction = "LR",
  onNodeClick,
  isFullscreen = false,
  onToggleFullscreen,
  observedOrderEdges,
}) => {
  const theme = useTheme();
  const [isHovering, setIsHovering] = useState(false);
  const flow = useMemo(
    () =>
      isLoading || isError || !data
        ? EMPTY_FLOW
        : buildFlowData(data, direction, theme, observedOrderEdges),
    [data, direction, isError, isLoading, theme, observedOrderEdges],
  );

  const [nodes, setNodes, onNodesChange] = useNodesState(flow.nodes);
  const nodesInitialized = useNodesInitialized();
  const { getInternalNode } = useReactFlow();

  // Once React Flow has measured every node, the drawn boxes and handle
  // points: position and size from the nodes state, handle boxes from React
  // Flow's internal node. Null until then (and in jsdom, which measures
  // nothing), so the label pass uses the layout boxes. A position is the
  // center of the drawn box (NODE_ORIGIN), but measuredPlacementGeometry,
  // like the handle boxes, counts from its top-left corner, so it is given
  // that corner.
  const measuredGeometry = useMemo(() => {
    if (!nodesInitialized) return null;
    const measuredNodes = nodes.map((node) => {
      const internal = getInternalNode?.(node.id);
      return {
        id: node.id,
        position:
          node.position &&
          boxTopLeft(
            node.position,
            node.measured?.width,
            node.measured?.height,
          ),
        measured: node.measured,
        handleBounds: internal?.internals?.handleBounds,
      };
    });
    return measuredPlacementGeometry(measuredNodes, direction);
  }, [direction, getInternalNode, nodes, nodesInitialized]);

  // The label pass takes each node's position as the top-left corner of its
  // AGENT_NODE_WIDTH x AGENT_NODE_HEIGHT layout box, so it is given the flow
  // with those corners in place of the centers. Only the edges it returns
  // are used.
  const placementFlow = useMemo(
    () => ({
      nodes: flow.nodes.map((node) => ({
        id: node.id,
        position: layoutBoxTopLeft(node.position),
      })),
      edges: flow.edges,
    }),
    [flow],
  );

  // The label pass moves any "×N" chip of the "As it ran" layer whose default
  // spot would cover a node or another label; it returns the edges unchanged
  // when there is nothing to move.
  const layoutEdges = useMemo(
    () =>
      withObservedOrderLabelPlacements(
        placementFlow,
        direction,
        measuredGeometry,
      ).edges,
    [direction, placementFlow, measuredGeometry],
  );
  const [edges, setEdges, onEdgesChange] = useEdgesState(layoutEdges);

  // Separate effects: placing chips again must not reset the nodes, which
  // would drop their measured sizes. Nor must a new flow whose nodes are the
  // ones already held (see holdsLaidOutNodes).
  useEffect(() => {
    setNodes((current) =>
      holdsLaidOutNodes(current, flow.nodes) ? current : flow.nodes,
    );
  }, [flow.nodes, setNodes]);
  useEffect(() => {
    setEdges(layoutEdges);
  }, [layoutEdges, setEdges]);

  if (isLoading) {
    return (
      <Box
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          flexDirection: "column",
          gap: 1,
          height: 80,
        }}
      >
        <CircularProgress size={20} />
        <Typography
          variant="body2"
          color="text.secondary"
          sx={{ fontSize: 11 }}
        >
          {GRAPH_LOADING_MESSAGE}
        </Typography>
      </Box>
    );
  }

  if (isError) {
    return (
      <Box
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          height: 80,
          color: "text.disabled",
        }}
      >
        <Typography variant="body2" sx={{ fontSize: 11 }}>
          {refusal ||
            "We couldn't load the agent graph. Please retry in a moment."}
        </Typography>
      </Box>
    );
  }

  if (pollingPaused && !data) {
    return (
      <Box
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          height: 80,
          color: "text.disabled",
        }}
      >
        <Typography role="status" variant="body2" sx={{ fontSize: 11 }}>
          {AGGREGATION_POLLING_PAUSED_MESSAGE}
        </Typography>
      </Box>
    );
  }

  if (!data?.nodes?.length) {
    return (
      <Box
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          height: 80,
          color: "text.disabled",
        }}
      >
        <Typography variant="body2" sx={{ fontSize: 11 }}>
          No agent graph data available
        </Typography>
      </Box>
    );
  }

  const collapsedNotice = collapsedGraphNotice(data);

  return (
    <Box
      sx={{
        height: "100%",
        minHeight: 120,
        width: "100%",
        position: "relative",
        bgcolor: "background.paper",
      }}
      onMouseEnter={() => setIsHovering(true)}
      onMouseLeave={() => setIsHovering(false)}
    >
      {pollingPaused && (
        <Typography
          role="status"
          variant="caption"
          color="text.secondary"
          sx={{
            position: "absolute",
            zIndex: 2,
            top: 4,
            left: "50%",
            transform: "translateX(-50%)",
            bgcolor: "background.paper",
            px: 1,
            borderRadius: "4px",
            whiteSpace: "nowrap",
          }}
        >
          {AGGREGATION_POLLING_PAUSED_MESSAGE}
        </Typography>
      )}
      {collapsedNotice && (
        <Typography
          role="note"
          variant="caption"
          color="text.secondary"
          sx={{
            position: "absolute",
            zIndex: 2,
            // Let hovers, clicks and drags reach the nodes underneath.
            pointerEvents: "none",
            bottom: 4,
            left: 8,
            maxWidth: "calc(100% - 16px)",
            bgcolor: "background.paper",
            border: "1px solid",
            borderColor: "divider",
            px: 1,
            py: 0.25,
            borderRadius: "4px",
          }}
        >
          {collapsedNotice}
        </Typography>
      )}
      <ReactFlow
        nodes={nodes}
        edges={edges}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        nodeOrigin={NODE_ORIGIN}
        nodesConnectable={false}
        elementsSelectable={false}
        zoomOnScroll={false}
        onNodeClick={(_, node) => {
          if (isFilterableAgentNode(node?.data) && onNodeClick) {
            onNodeClick(node.data);
          }
        }}
        fitView
        fitViewOptions={{ padding: 0.2, maxZoom: 1.3 }}
        minZoom={0.3}
        maxZoom={2}
        proOptions={{ hideAttribution: true }}
      >
        {(isHovering || isFullscreen) && (
          <ZoomControls
            isFullscreen={isFullscreen}
            onToggleFullscreen={onToggleFullscreen}
          />
        )}
      </ReactFlow>
    </Box>
  );
};

AgentGraphInner.propTypes = {
  data: PropTypes.object,
  isLoading: PropTypes.bool,
  isError: PropTypes.bool,
  refusal: PropTypes.string,
  pollingPaused: PropTypes.bool,
  direction: PropTypes.oneOf(["LR", "TB"]),
  onNodeClick: PropTypes.func,
  isFullscreen: PropTypes.bool,
  onToggleFullscreen: PropTypes.func,
  observedOrderEdges: observedOrderEdgesPropType,
};

const AgentGraph = (props) => (
  <FullscreenGraphDialog
    onNodeClick={props.onNodeClick}
    renderGraph={({ isFullscreen, onToggleFullscreen, onNodeClick }) => (
      <ReactFlowProvider>
        <AgentGraphInner
          {...props}
          isFullscreen={isFullscreen}
          onToggleFullscreen={onToggleFullscreen}
          onNodeClick={onNodeClick}
        />
      </ReactFlowProvider>
    )}
  />
);

AgentGraph.propTypes = {
  data: PropTypes.object,
  isLoading: PropTypes.bool,
  isError: PropTypes.bool,
  refusal: PropTypes.string,
  pollingPaused: PropTypes.bool,
  direction: PropTypes.oneOf(["LR", "TB"]),
  onNodeClick: PropTypes.func,
  observedOrderEdges: observedOrderEdgesPropType,
};

export default AgentGraph;
