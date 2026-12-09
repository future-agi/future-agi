import React, { useState, useCallback, useMemo, useRef } from "react";
import PropTypes from "prop-types";
import { Box, Tab, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { SegmentedTabs } from "src/components/tabs/tabs";
import AgentGraph from "src/sections/projects/LLMTracing/GraphSection/AgentGraph";
import TraceTreeV2 from "./TraceTreeV2";
import SpanTreeTimeline from "./SpanTreeTimeline";
import { buildObservedOrderEdges, buildTraceGraph } from "./buildTraceGraph";
import { withoutTimingSpans } from "./timingSpans";

// Agent Graph views (TH-11549). "structure" is the topology graph (default);
// "as_it_ran" overlays the observed sibling order of this one trace.
const GRAPH_VIEW = { STRUCTURE: "structure", AS_IT_RAN: "as_it_ran" };

// Memoized agent graph from span tree — uses buildTraceGraph for grouping.
// Click cycles through spans belonging to the clicked node.
/**
 * @typedef {{
 *   spans?: Array<object>,
 *   onSelectSpan?: (spanId: string) => void,
 * }} TraceAgentGraphProps
 */
/** @type {import("react").NamedExoticComponent<TraceAgentGraphProps>} */
export const TraceAgentGraph = React.memo(({ spans, onSelectSpan }) => {
  const graphData = useMemo(() => buildTraceGraph(spans), [spans]);
  // Local view state only: not saved to the display config, storage or URL.
  const [graphView, setGraphView] = useState(GRAPH_VIEW.STRUCTURE);
  // Same span tree as buildTraceGraph, so both builders share node keys.
  // undefined in Structure mode keeps AgentGraph identical to the topology view.
  const observedOrderEdges = useMemo(
    () =>
      graphView === GRAPH_VIEW.AS_IT_RAN
        ? buildObservedOrderEdges(spans)
        : undefined,
    [spans, graphView],
  );
  const clickIndexRef = useRef({});

  const handleNodeClick = useCallback(
    (node) => {
      // AgentGraph passes the clicked node's data object; accept an id too.
      const nodeId = typeof node === "string" ? node : node?.id;
      const spanIds = graphData?.nodeToSpanIds?.[nodeId];
      if (!spanIds?.length || !onSelectSpan) return;
      const prev = clickIndexRef.current[nodeId] || 0;
      const idx = prev < spanIds.length ? prev : 0;
      onSelectSpan(spanIds[idx]);
      clickIndexRef.current[nodeId] = (idx + 1) % spanIds.length;
    },
    [graphData, onSelectSpan],
  );

  if (!graphData?.nodes?.length) return null;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        overflow: "hidden",
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
          px: 1.5,
          py: 0.5,
          flexShrink: 0,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography variant="caption" fontWeight={600} color="text.secondary">
          Agent Graph
        </Typography>
        <SegmentedTabs
          value={graphView}
          onChange={(_, value) => setGraphView(value)}
          aria-label="Agent graph view"
          data-testid="agent-graph-view-toggle"
        >
          <Tab
            value={GRAPH_VIEW.STRUCTURE}
            label="Structure"
            data-testid="agent-graph-view-structure"
          />
          <Tab
            value={GRAPH_VIEW.AS_IT_RAN}
            label="As it ran"
            data-testid="agent-graph-view-as-it-ran"
          />
        </SegmentedTabs>
      </Box>
      {graphView === GRAPH_VIEW.AS_IT_RAN &&
        Array.isArray(observedOrderEdges) &&
        observedOrderEdges.length === 0 && (
          <Box sx={{ px: 1.5, py: 0.5, flexShrink: 0 }}>
            <Typography
              variant="caption"
              color="text.secondary"
              data-testid="observed-order-empty"
            >
              No sequential steps in this trace
            </Typography>
          </Box>
        )}
      <Box sx={{ flex: 1, minHeight: 0 }}>
        <AgentGraph
          data={graphData}
          isLoading={false}
          onNodeClick={handleNodeClick}
          direction="TB"
          observedOrderEdges={observedOrderEdges}
        />
      </Box>
    </Box>
  );
});

TraceAgentGraph.displayName = "TraceAgentGraph";
TraceAgentGraph.propTypes = {
  spans: PropTypes.array,
  onSelectSpan: PropTypes.func,
};

// Left panel with vertical resizable split: Tree/Timeline (top) + Agent Graph (bottom).
const LeftPanelSplit = ({
  stacked = false,
  leftPanelWidth,
  viewMode,
  spans,
  selectedSpanId,
  onSelectSpan,
  visibleMetrics,
  setVisibleMetrics,
  showAgentGraph,
  onRefresh,
  traceIssues = [],
  activeClusterId = null,
  defaultCompressed = false,
  onSelectIssue,
  onOpenIssue,
  traceSummary = null,
  summaryRootSpanId,
}) => {
  const [showTimingSpans, setShowTimingSpans] = useState(false);
  const [isKeyPathMode, setIsKeyPathMode] = useState(Boolean(defaultCompressed));
  const graphSpans = useMemo(() => showTimingSpans ? spans : withoutTimingSpans(spans || []), [spans, showTimingSpans]);
  const [topPercent, setTopPercent] = useState(showAgentGraph ? 50 : 100);
  const containerRef = useRef(null);

  const handleVDragStart = useCallback(
    (e) => {
      e.preventDefault();
      const startY = e.clientY;
      const startPct = topPercent;
      const container = containerRef.current;
      if (!container) return;
      const containerH = container.offsetHeight;

      const onMove = (moveE) => {
        const diff = moveE.clientY - startY;
        const newPct = startPct + (diff / containerH) * 100;
        setTopPercent(Math.min(85, Math.max(25, newPct)));
      };
      const onUp = () => {
        document.removeEventListener("mousemove", onMove);
        document.removeEventListener("mouseup", onUp);
      };
      document.addEventListener("mousemove", onMove);
      document.addEventListener("mouseup", onUp);
    },
    [topPercent],
  );

  const { spanCount, hasErrorFeedAnnotations } = useMemo(() => {
    let count = 0;
    let hasEf = false;
    const walk = (list) => {
      for (const e of list || []) {
        count += 1;
        if (e?.observation_span?.span_attributes?.["error_feed.step"] != null) {
          hasEf = true;
        }
        if (e?.children?.length) walk(e.children);
      }
    };
    walk(spans);
    return { spanCount: count, hasErrorFeedAnnotations: hasEf };
  }, [spans]);

  // Keep dense (> 25 spans) key-path lists uncluttered while leaving Agent Graph available in All mode.
  const showGraph =
    showAgentGraph &&
    spans?.length > 0 &&
    !(isKeyPathMode && hasErrorFeedAnnotations && spanCount > 25);

  return (
    <Box
      ref={containerRef}
      sx={{
        width: !stacked && leftPanelWidth != null ? `${leftPanelWidth}%` : "100%",
        ...(stacked && { flexBasis: "40%", minHeight: 0 }),
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
        [stacked ? "borderBottom" : "borderRight"]: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      {/* Top: Trace Tree / Timeline */}
      <Box
        sx={{
          height: showGraph ? `${topPercent}%` : "100%",
          display: "flex",
          flexDirection: "column",
          overflow: viewMode === "tree" ? "hidden" : "auto",
          flexShrink: 0,
        }}
      >
        {viewMode === "tree" ? (
          <TraceTreeV2
            spans={spans}
            selectedSpanId={selectedSpanId}
            onSelectSpan={onSelectSpan}
            showMetrics={
              visibleMetrics?.latency ||
              visibleMetrics?.tokens ||
              visibleMetrics?.cost
            }
            visibleMetrics={visibleMetrics}
            onToggleMetrics={
              setVisibleMetrics
                ? () =>
                    setVisibleMetrics((prev) => {
                      const next = !(prev.latency || prev.tokens);
                      return { ...prev, latency: next, tokens: next };
                    })
                : undefined
            }
            onRefresh={onRefresh}
            showTimingSpans={showTimingSpans}
            onTimingVisibilityChange={setShowTimingSpans}
            traceIssues={traceIssues}
            activeClusterId={activeClusterId}
            defaultCompressed={defaultCompressed}
            onTreeModeChange={(mode) => setIsKeyPathMode(mode === "key_path")}
            onSelectIssue={onSelectIssue}
            onOpenIssue={onOpenIssue}
            traceSummary={traceSummary}
            summaryRootSpanId={summaryRootSpanId}
          />
        ) : (
          <SpanTreeTimeline
            spans={spans}
            selectedSpanId={selectedSpanId}
            onSelectSpan={onSelectSpan}
            traceSummary={traceSummary}
            summaryRootSpanId={summaryRootSpanId}
          />
        )}
      </Box>

      {/* Horizontal resizable divider */}
      {showGraph && (
        <Box
          onMouseDown={handleVDragStart}
          sx={{
            height: 6,
            cursor: "row-resize",
            flexShrink: 0,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            borderTop: "1px solid",
            borderBottom: "1px solid",
            borderColor: "divider",
            "&:hover": { bgcolor: "action.hover" },
          }}
        >
          <Iconify
            icon="solar:menu-dots-linear"
            width={16}
            color="text.disabled"
          />
        </Box>
      )}

      {/* Bottom: Agent Graph */}
      {showGraph && (
        <Box
          sx={{
            height: `${100 - topPercent}%`,
            overflow: "hidden",
            flexShrink: 0,
          }}
        >
          <TraceAgentGraph spans={graphSpans} onSelectSpan={onSelectSpan} />
        </Box>
      )}
    </Box>
  );
};

LeftPanelSplit.propTypes = {
  stacked: PropTypes.bool,
  leftPanelWidth: PropTypes.number,
  viewMode: PropTypes.string,
  spans: PropTypes.array,
  selectedSpanId: PropTypes.string,
  onSelectSpan: PropTypes.func,
  visibleMetrics: PropTypes.object,
  setVisibleMetrics: PropTypes.func,
  showAgentGraph: PropTypes.bool,
  onRefresh: PropTypes.func,
  traceIssues: PropTypes.array,
  activeClusterId: PropTypes.string,
  defaultCompressed: PropTypes.bool,
  onSelectIssue: PropTypes.func,
  onOpenIssue: PropTypes.func,
  traceSummary: PropTypes.object,
  summaryRootSpanId: PropTypes.string,
};

export default LeftPanelSplit;
