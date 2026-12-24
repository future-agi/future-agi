import React, {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  Divider,
  IconButton,
  LinearProgress,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import {
  useInfiniteQuery,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import SessionHistory from "src/sections/projects/TracesDrawer/SessionHistory";
import { useScrollEnd } from "src/hooks/use-scroll-end";
import { canonicalKeys, formatMs } from "src/utils/utils";
import SpanTreeTimeline from "src/components/traceDetail/SpanTreeTimeline";
import SpanDetailPane from "src/components/traceDetail/SpanDetailPane";
import LeftPanelSplit from "src/components/traceDetail/TraceLeftPanel";
import DrawerToolbar, {
  ToolbarPill,
} from "src/components/traceDetail/DrawerToolbar";
import TraceDisplayPanel, {
  DEFAULT_VIEW_CONFIG,
} from "src/components/traceDetail/TraceDisplayPanel";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import {
  useGetSavedViews,
  useDeleteSavedView,
} from "src/api/project/saved-views";
import { TRACE_DRAWER_TAB_TYPE } from "src/api/project/saved-view-types";
import ImagineTab from "src/components/imagine/ImagineTab";
import useImagineStore from "src/components/imagine/useImagineStore";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import { AGENT_TYPES } from "src/sections/agents/constants";
import { useVoiceCallDetail } from "src/sections/agents/helper";
import VoiceDetailDrawerV2 from "src/components/VoiceDetailDrawerV2";
import ChatDetailDrawerV2 from "src/components/ChatDetailDrawerV2";
import ContentUnavailableChip from "src/components/traceDetailDrawer/ContentUnavailableChip";
import { knownUnavailableSides } from "src/components/traceDetailDrawer/contentUnavailable";
import {
  Answers,
  Fields,
  Section as ReviewSection,
} from "src/sections/review-link/ReviewLinkItemCard";

const CustomJsonViewer = lazy(
  () => import("src/components/custom-json-viewer/CustomJsonViewer"),
);

const SOURCE_LABELS = {
  dataset_row: "Dataset Row",
  trace: "Trace",
  observation_span: "Span",
  prototype_run: "Prototype",
  call_execution: "Simulation",
  trace_session: "Session",
};

const ANNOTATION_WORKSPACE_HIDDEN_VOICE_ACTION_IDS = ["queue", "tags"];

function neutralChipSx(theme, height = 22) {
  return {
    height,
    fontSize: 11,
    fontWeight: 600,
    borderColor: "divider",
    bgcolor: "background.neutral",
    color: "text.secondary",
    "& .MuiChip-label": { px: 0.75 },
  };
}

export default function ContentPanel({ item }) {
  if (!item) return null;

  const content = item.source_content;
  const sourceType = item.source_type;

  if (sourceType === "pairwise") return <PairContent content={content} />;

  // An item that reviews an experiment's answer keeps its own copy of it, so
  // it shows even after its dataset row is deleted.
  if (item.review_content)
    return <ReviewContent review={item.review_content} source={content} />;

  if (content?.deleted) {
    return (
      <Box sx={{ p: 3, textAlign: "center" }}>
        <Typography color="text.secondary">
          Source item has been deleted.
        </Typography>
      </Box>
    );
  }

  // For trace / observation_span, show the full trace view inline
  // Voice traces (conversation root span) get the voice-specific UI
  if (sourceType === "trace" || sourceType === "observation_span") {
    const traceId = content?.trace_id;
    const isVoiceTrace =
      content?.observation_type === "conversation" ||
      content?.project_source === "simulator";
    const spanId =
      sourceType === "observation_span" ? content?.span_id : undefined;
    // The same trace id can live in several projects; the content above was
    // read from the queue item's copy, so pin the detail reads to it.
    const projectId = content?.project_id || undefined;

    if (traceId && sourceType === "trace" && isVoiceTrace) {
      // Voice calls mount the embedded drawer which manages its own
      // scroll; skip the padding/overflow wrapper the other sources use
      // so the drawer can fill the full content panel height.
      return (
        <Box sx={{ height: "100%", minHeight: 0, display: "flex" }}>
          <VoiceCallContent traceId={traceId} projectId={projectId} />
        </Box>
      );
    }

    if (traceId) {
      return (
        <InlineTraceView
          traceId={traceId}
          spanId={spanId}
          projectId={projectId}
        />
      );
    }
    // Fallback to simple view if no trace_id
  }

  // For call_execution, show the full simulation detail view inline.
  // Voice calls use the shared VoiceDetailDrawerV2; chat simulations keep
  // the chat-specific detail layout.
  if (sourceType === "call_execution") {
    return <SimulationContent hideAnnotationTab={true} content={content} />;
  }

  return (
    <Box sx={{ p: 3, overflow: "auto", height: "100%", minWidth: 0 }}>
      <Chip
        label={SOURCE_LABELS[sourceType] || sourceType}
        size="small"
        variant="outlined"
        sx={(theme) => ({ ...neutralChipSx(theme), mb: 2 })}
      />

      {sourceType === "dataset_row" && <DatasetRowContent content={content} />}
      {sourceType === "trace" && <TraceContent content={content} />}
      {sourceType === "observation_span" && <SpanContent content={content} />}
      {sourceType === "prototype_run" && <PrototypeContent content={content} />}
      {sourceType === "trace_session" && <SessionContent content={content} />}
    </Box>
  );
}

ContentPanel.propTypes = {
  item: PropTypes.object,
};

// ---------------------------------------------------------------------------
// Inline Trace View — renders the new TraceDetailDrawerV2 layout inline
// (TraceTreeV2 + SpanDetailPane) for the annotation queue workspace.
// ---------------------------------------------------------------------------
function findEntryBySpanId(entries, spanId) {
  if (!entries || !spanId) return null;
  for (const entry of entries) {
    if (entry?.observation_span?.id === spanId) return entry;
    if (entry?.children?.length) {
      const found = findEntryBySpanId(entry.children, spanId);
      if (found) return found;
    }
  }
  return null;
}

const READ_ONLY_TAB_TOOLTIP = "Open trace project to edit the view";

function InlineTraceView({ traceId, spanId, projectId: pinnedProjectId }) {
  const queryClient = useQueryClient();
  const { data, isLoading } = useGetTraceDetail(traceId, {
    projectId: pinnedProjectId,
  });
  const projectId = data?.trace?.project || pinnedProjectId;
  const sessionId = data?.trace?.session;
  const [showSession, setShowSession] = useState(false);

  // Drop session overlay when the queue item / trace changes.
  useEffect(() => {
    setShowSession(false);
  }, [traceId]);

  // Saved views — includes both traces-type custom views and imagine tabs.
  const { data: savedViewsData } = useGetSavedViews(projectId);
  const { mutate: deleteSavedView } = useDeleteSavedView(projectId);
  const [deleteTabId, setDeleteTabId] = useState(null);
  const customViews = useMemo(
    () => savedViewsData?.customViews || savedViewsData?.custom_views || [],
    [savedViewsData],
  );

  // Tabs: Trace (default) + saved traces-views + saved Imagine views.
  // When the user clicks "+ Imagine" we tack on a transient __new_imagine__
  // tab that lives only until they save or close it.
  const [activeDrawerTab, setActiveDrawerTab] = useState("trace");
  const drawerTabs = useMemo(() => {
    const tabs = [
      {
        id: "trace",
        label: "Trace",
        icon: "solar:link-linear",
        isDefault: true,
      },
    ];
    customViews.forEach((v) => {
      const type = v.tab_type || v.tabType;
      // The trace drawer's display for everyone is a setting, not a tab.
      if (type === TRACE_DRAWER_TAB_TYPE) return;
      const isImagine = type === "imagine";
      tabs.push({
        id: v.id,
        label: v.name,
        icon: isImagine
          ? "solar:stars-minimalistic-linear"
          : "solar:link-linear",
        isDefault: false,
        config: v.config,
        visibility: v.visibility,
        tabType: isImagine ? "imagine" : "traces",
      });
    });
    if (activeDrawerTab === "__new_imagine__") {
      tabs.push({
        id: "__new_imagine__",
        label: "Imagine",
        icon: "solar:stars-minimalistic-linear",
        isDefault: false,
        tabType: "imagine",
      });
    }
    return tabs;
  }, [customViews, activeDrawerTab]);

  const isImagineActive =
    activeDrawerTab === "__new_imagine__" ||
    drawerTabs.find((t) => t.id === activeDrawerTab)?.tabType === "imagine";

  const handleCreateImagineTab = useCallback(() => {
    useImagineStore.getState().reset();
    setActiveDrawerTab("__new_imagine__");
  }, []);

  const handleCloseTab = useCallback((tabId) => {
    if (tabId === "trace") return;
    if (tabId === "__new_imagine__") {
      setActiveDrawerTab("trace");
      return;
    }
    setDeleteTabId(tabId);
  }, []);
  const [viewMode, setViewMode] = useState(DEFAULT_VIEW_CONFIG.viewMode);
  const [spanTypeFilter, setSpanTypeFilter] = useState(
    DEFAULT_VIEW_CONFIG.spanTypeFilter,
  );
  const [visibleMetrics, setVisibleMetrics] = useState(
    DEFAULT_VIEW_CONFIG.visibleMetrics,
  );
  const [showAgentGraph, setShowAgentGraph] = useState(
    DEFAULT_VIEW_CONFIG.showAgentGraph,
  );
  const [displayAnchorEl, setDisplayAnchorEl] = useState(null);

  // Apply config from a saved view tab (or reset on default).
  const handleTabChange = useCallback(
    (tabId) => {
      setActiveDrawerTab(tabId);
      if (tabId === "trace") {
        setViewMode(DEFAULT_VIEW_CONFIG.viewMode);
        setSpanTypeFilter(DEFAULT_VIEW_CONFIG.spanTypeFilter);
        setVisibleMetrics(DEFAULT_VIEW_CONFIG.visibleMetrics);
        setShowAgentGraph(DEFAULT_VIEW_CONFIG.showAgentGraph);
        return;
      }
      const tab = drawerTabs.find((t) => t.id === tabId);
      if (tab?.config) {
        const display = tab.config.display || tab.config;
        if (display.viewMode) setViewMode(display.viewMode);
        if (display.spanTypeFilter !== undefined)
          setSpanTypeFilter(display.spanTypeFilter);
        if (display.visibleMetrics) setVisibleMetrics(display.visibleMetrics);
        if (display.showAgentGraph !== undefined)
          setShowAgentGraph(display.showAgentGraph);
      }
    },
    [drawerTabs],
  );

  const handleResetView = useCallback(() => {
    setViewMode(DEFAULT_VIEW_CONFIG.viewMode);
    setSpanTypeFilter(DEFAULT_VIEW_CONFIG.spanTypeFilter);
    setVisibleMetrics(DEFAULT_VIEW_CONFIG.visibleMetrics);
    setShowAgentGraph(DEFAULT_VIEW_CONFIG.showAgentGraph);
  }, []);

  // Span selection.
  const [selectedSpanId, setSelectedSpanId] = useState(spanId || null);
  useEffect(() => {
    setSelectedSpanId(spanId || null);
  }, [traceId, spanId]);

  const rawSpans = data?.observation_spans;

  // Apply span-type filter from display options.
  const spans = useMemo(() => {
    if (!rawSpans?.length) return rawSpans;
    const hasTypeFilter =
      spanTypeFilter &&
      Array.isArray(spanTypeFilter) &&
      spanTypeFilter.length > 0;
    if (!hasTypeFilter) return rawSpans;

    function filterTree(entries) {
      const out = [];
      for (const entry of entries) {
        const type = (
          entry?.observation_span?.observation_type || ""
        ).toLowerCase();
        const matches = spanTypeFilter.includes(type);
        const kids = entry.children?.length ? filterTree(entry.children) : [];
        if (matches || kids.length) {
          out.push({ ...entry, children: kids });
        }
      }
      return out;
    }
    return filterTree(rawSpans);
  }, [rawSpans, spanTypeFilter]);

  const rootSpanId = spans?.length ? spans[0]?.observation_span?.id : null;

  useEffect(() => {
    if (!selectedSpanId && rootSpanId) setSelectedSpanId(rootSpanId);
  }, [rootSpanId, selectedSpanId]);

  const handleSelectSpan = useCallback((id) => {
    setSelectedSpanId((prev) => (prev === id ? null : id));
  }, []);

  const selectedEntry = useMemo(
    () => findEntryBySpanId(spans, selectedSpanId),
    [spans, selectedSpanId],
  );

  if (isLoading) {
    return (
      <Box sx={{ p: 2 }}>
        <LinearProgress />
      </Box>
    );
  }

  // Session overlay — same SessionContent used for trace_session queue items.
  // Keeps the annotator in the queue workspace so they can return to the trace.
  if (showSession && sessionId) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          minHeight: 0,
          bgcolor: "background.paper",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 1.5,
            py: 0.75,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
            minHeight: 36,
          }}
        >
          <Button
            size="small"
            variant="text"
            color="inherit"
            startIcon={<Iconify icon="solar:arrow-left-linear" width={14} />}
            onClick={() => setShowSession(false)}
            sx={{
              minWidth: 0,
            }}
          >
            Back to trace
          </Button>
          <Divider orientation="vertical" flexItem sx={{ my: 0.5 }} />
          <Typography
            variant="body2"
            sx={{ fontSize: 11, color: "text.secondary", fontWeight: 500 }}
          >
            Session
          </Typography>
        </Stack>
        <Box sx={{ flex: 1, minHeight: 0, overflow: "hidden", p: 2 }}>
          <SessionContent content={{ session_id: sessionId }} />
        </Box>
      </Box>
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
        bgcolor: "background.paper",
      }}
    >
      {/* Tabs toolbar — includes the "+ Imagine" button so users can pivot
          to an Imagine view from the annotate workspace. Saved views
          themselves stay read-only (no rename/edit here). */}
      <DrawerToolbar
        tabs={drawerTabs}
        activeTabId={activeDrawerTab}
        onTabChange={handleTabChange}
        onCloseTab={handleCloseTab}
        onCreateImagineTab={handleCreateImagineTab}
        onDisplayOpen={(el) => setDisplayAnchorEl(el)}
        readOnly
        readOnlyTabTooltip={READ_ONLY_TAB_TOOLTIP}
        hideFilter
        rightSlot={
          sessionId ? (
            <ToolbarPill
              icon="solar:chat-round-line-linear"
              label="View session"
              onClick={() => setShowSession(true)}
            />
          ) : null
        }
      />

      {/* Display options popover */}
      <TraceDisplayPanel
        anchorEl={displayAnchorEl}
        open={Boolean(displayAnchorEl)}
        onClose={() => setDisplayAnchorEl(null)}
        viewMode={viewMode}
        onViewModeChange={setViewMode}
        spanTypeFilter={spanTypeFilter}
        onSpanTypeFilterChange={setSpanTypeFilter}
        visibleMetrics={visibleMetrics}
        onToggleMetric={(metric) =>
          setVisibleMetrics((prev) => ({ ...prev, [metric]: !prev[metric] }))
        }
        showAgentGraph={showAgentGraph}
        onToggleAgentGraph={() => setShowAgentGraph((prev) => !prev)}
        onResetView={handleResetView}
        hideSetDefault
      />

      {/* Body: Imagine view OR trace tree / timeline + span detail */}
      <Box
        sx={{
          display: "flex",
          flexDirection: isImagineActive
            ? "column"
            : viewMode === "timeline"
              ? "column"
              : "row",
          flex: 1,
          minHeight: 0,
          overflow: "hidden",
        }}
      >
        {isImagineActive ? (
          <ImagineTab
            traceId={traceId}
            projectId={projectId}
            entityType="trace"
            traceData={{
              trace: data?.trace,
              spans: rawSpans,
              summary: data?.summary,
              graph: data?.graph,
            }}
            readOnly={activeDrawerTab !== "__new_imagine__"}
            savedViewId={
              activeDrawerTab !== "__new_imagine__" ? activeDrawerTab : null
            }
            savedWidgets={
              drawerTabs.find((t) => t.id === activeDrawerTab)?.config?.widgets
            }
            savedConversationId={
              drawerTabs.find((t) => t.id === activeDrawerTab)?.config
                ?.conversation_id ||
              drawerTabs.find((t) => t.id === activeDrawerTab)?.config
                ?.conversationId
            }
            onSaved={(viewId) => {
              queryClient.invalidateQueries({
                queryKey: ["saved-views", projectId],
              });
              // Open the view just saved, so its analysis can run
              if (viewId) setActiveDrawerTab(viewId);
            }}
          />
        ) : viewMode === "timeline" ? (
          <>
            <Box
              sx={{
                flex: selectedEntry ? "0 0 55%" : 1,
                overflow: "auto",
                borderBottom: selectedEntry ? "1px solid" : "none",
                borderColor: "divider",
              }}
            >
              <SpanTreeTimeline
                spans={spans}
                selectedSpanId={selectedSpanId}
                onSelectSpan={handleSelectSpan}
              />
            </Box>
            {selectedEntry && (
              <Box
                sx={{
                  flex: 1,
                  overflow: "auto",
                  display: "flex",
                  flexDirection: "column",
                  minHeight: 0,
                }}
              >
                <SpanDetailPane
                  entry={selectedEntry}
                  allSpans={spans}
                  traceStartTime={
                    spans?.length
                      ? spans[0]?.observation_span?.start_time
                      : null
                  }
                  isRootSpan={selectedSpanId === rootSpanId}
                  traceTags={data?.trace?.tags || []}
                  projectId={projectId}
                  onSelectSpan={handleSelectSpan}
                />
              </Box>
            )}
          </>
        ) : (
          <>
            <LeftPanelSplit
              leftPanelWidth={40}
              viewMode={viewMode}
              spans={spans}
              selectedSpanId={selectedSpanId}
              onSelectSpan={handleSelectSpan}
              visibleMetrics={visibleMetrics}
              setVisibleMetrics={setVisibleMetrics}
              showAgentGraph={showAgentGraph}
            />
            <Box
              sx={{
                flex: 1,
                overflow: "auto",
                display: "flex",
                flexDirection: "column",
                minHeight: 0,
              }}
            >
              {selectedEntry ? (
                <SpanDetailPane
                  entry={selectedEntry}
                  allSpans={spans}
                  traceStartTime={
                    spans?.length
                      ? spans[0]?.observation_span?.start_time
                      : null
                  }
                  isRootSpan={selectedSpanId === rootSpanId}
                  traceTags={data?.trace?.tags || []}
                  projectId={projectId}
                  onSelectSpan={handleSelectSpan}
                />
              ) : (
                <Box
                  sx={{
                    p: 3,
                    textAlign: "center",
                    color: "text.secondary",
                    mt: 8,
                  }}
                >
                  <Typography variant="body2" fontSize={11}>
                    Select a span to view details
                  </Typography>
                </Box>
              )}
            </Box>
          </>
        )}
      </Box>

      <ConfirmDialog
        open={Boolean(deleteTabId)}
        onClose={() => setDeleteTabId(null)}
        title="Delete view"
        content={`Are you sure you want to delete "${drawerTabs.find((t) => t.id === deleteTabId)?.label || "this view"}"? This action cannot be undone.`}
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={() => {
              const tabId = deleteTabId;
              setDeleteTabId(null);
              if (!tabId) return;
              deleteSavedView(tabId, {
                onSuccess: () => {
                  if (activeDrawerTab === tabId) setActiveDrawerTab("trace");
                  enqueueSnackbar("View deleted", { variant: "info" });
                },
                onError: () => {
                  enqueueSnackbar("Failed to delete view", {
                    variant: "error",
                  });
                },
              });
            }}
          >
            Delete
          </Button>
        }
      />
    </Box>
  );
}

InlineTraceView.propTypes = {
  traceId: PropTypes.string,
  spanId: PropTypes.string,
  projectId: PropTypes.string,
};

// ---------------------------------------------------------------------------
// VoiceCallContent — renders the voice call inline in the annotation
// workspace using the shared VoiceDetailDrawerV2. We used to rebuild
// the call log UI by hand here, which fell behind the new drawer every
// time we shipped a feature. Mounting the drawer directly keeps the
// annotate view and the main simulate/observe drawers in lockstep.
// ---------------------------------------------------------------------------
function VoiceCallContent({ traceId, projectId }) {
  const { data: callData, isLoading } = useVoiceCallDetail(traceId, {
    enabled: true,
    projectId,
  });

  if (isLoading) {
    return (
      <Box sx={{ py: 4 }}>
        <LinearProgress />
      </Box>
    );
  }

  if (!callData) {
    return <InlineTraceView traceId={traceId} projectId={projectId} />;
  }

  const drawerData = {
    // Annotation workspace sources voice traces from simulate — keep
    // the module as "simulate" so the drawer wires up the simulate
    // analytics / path analysis / audio paths correctly.
    module: "simulate",
    id: traceId,
    trace_id: traceId,
    call_execution_id: callData.call_execution_id,
    test_execution_id: callData.test_execution_id,
    // Needed by VoiceDetailDrawerV2 to fetch saved views (Imagine tabs) —
    // the annotate route has no `observeId` URL param, so the drawer falls
    // back to data.project_id.
    project_id: callData.project_id,
    status: callData.status,
    simulationCallType: "voice",
    callType: callData.call_type,
    call_type: callData.call_type,
    timestamp: callData.created_at || callData.started_at,
    duration: callData.duration_seconds,
    scenario: callData.scenario_name,
    scenarioId: callData.scenario_id,
    scenario_id: callData.scenario_id,
    scenario_graph: callData.scenario_graph || {},
    scenario_graph_id: callData.scenario_graph_id,
    scenarioColumns: callData.scenario_columns || {},
    customerName: callData.customer_name || callData.phone_number,
    phoneNumber: callData.phone_number,
    endedReason: callData.ended_reason,
    overallScore: callData.overall_score,
    transcript: callData.transcript || [],
    // Flat recording format — merge span-attribute URLs with raw_log fallbacks
    recording: {
      combined:
        callData.recording?.mono?.combined_url || callData.recording_url || "",
      stereo:
        callData.recording?.stereo_url || callData.stereo_recording_url || "",
      assistant: callData.recording?.mono?.assistant_url || "",
      customer: callData.recording?.mono?.customer_url || "",
    },
    recordings: callData.recording,
    recordingAvailable:
      callData.recording_available ??
      !!(
        callData.recording?.mono?.combined_url ||
        callData.recording?.stereo_url ||
        callData.recording_url
      ),
    audioUrl:
      callData.recording?.mono?.combined_url ||
      callData.recording?.stereo_url ||
      callData.recording_url,
    callSummary: callData.call_summary,
    customerLatencyMetrics: callData.customer_latency_metrics,
    customerCostBreakdown: callData.customer_cost_breakdown,
    evalMetrics: callData.eval_outputs || {},
    evalOutputs: callData.eval_outputs || {},
    overallStatus: callData.overall_status || callData.status,
    turn_count: callData.turn_count,
    talk_ratio: callData.talk_ratio,
    agent_talk_percentage: callData.agent_talk_percentage,
    avg_agent_latency_ms: callData.avg_agent_latency_ms,
    user_wpm: callData.user_wpm,
    bot_wpm: callData.bot_wpm,
    user_interruption_count: callData.user_interruption_count,
    ai_interruption_count: callData.ai_interruption_count,
    // Key must be snake_case: VoiceRightPanel reads `data.observation_span`
    // to pull the root conversation span (and its `span_attributes.raw_log` +
    // `call_logs`) that drive the Attributes and Logs tabs.
    observation_span: callData.observation_span || [],
    traceId,
  };

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        minWidth: 0,
        minHeight: 0,
        width: "100%",
        height: "100%",
      }}
    >
      <VoiceDetailDrawerV2
        data={drawerData}
        onClose={() => {}}
        hasPrev={false}
        hideAnnotationTab={true}
        hiddenActionIds={ANNOTATION_WORKSPACE_HIDDEN_VOICE_ACTION_IDS}
        hasNext={false}
        scenarioId={drawerData.scenarioId}
        embedded
      />
    </Box>
  );
}

VoiceCallContent.propTypes = {
  traceId: PropTypes.string,
  projectId: PropTypes.string,
};

// ---------------------------------------------------------------------------
// Typed field renderer — picks the right display based on data type
// ---------------------------------------------------------------------------
function FieldValue({ value, dataType }) {
  if (value === null || value === undefined) return <span>—</span>;

  const type = (dataType || "").toLowerCase();

  // Image
  if (type === "image" || type === "images") {
    return <ImageValue value={value} />;
  }

  // Audio
  if (type === "audio") {
    return <AudioValue value={value} />;
  }

  // Document / file
  if (type === "document") {
    return <DocumentValue value={value} />;
  }

  // JSON / array / object
  if (type === "json" || type === "array") {
    return <JsonValue value={value} />;
  }

  // Boolean
  if (type === "boolean") {
    const bool = value === "true" || value === true;
    return (
      <Chip
        label={bool ? "True" : "False"}
        color={bool ? "success" : "default"}
        size="small"
        variant="outlined"
      />
    );
  }

  // Auto-detect from value if no explicit type
  if (
    !type ||
    type === "text" ||
    type === "others" ||
    type === "integer" ||
    type === "float" ||
    type === "datetime" ||
    type === "persona"
  ) {
    // Try to detect image URLs/base64
    if (
      typeof value === "string" &&
      (value.startsWith("data:image") ||
        /\.(png|jpg|jpeg|gif|webp|svg)(\?|$)/i.test(value))
    ) {
      return <ImageValue value={value} />;
    }
    // Try to detect audio URLs/base64
    if (
      typeof value === "string" &&
      (value.startsWith("data:audio") ||
        /\.(mp3|wav|ogg|m4a|aac|flac|webm)(\?|$)/i.test(value))
    ) {
      return <AudioValue value={value} />;
    }
    // Try to detect JSON strings
    if (typeof value === "string" && value.length > 1) {
      const trimmed = value.trim();
      if (
        (trimmed.startsWith("{") && trimmed.endsWith("}")) ||
        (trimmed.startsWith("[") && trimmed.endsWith("]"))
      ) {
        try {
          const parsed = JSON.parse(trimmed);
          return <JsonValue value={parsed} />;
        } catch {
          // not JSON, fall through
        }
      }
    }
    // Object/array values
    if (typeof value === "object") {
      return <JsonValue value={value} />;
    }
  }

  // Default: plain text
  return <span>{String(value)}</span>;
}

FieldValue.propTypes = {
  value: PropTypes.any,
  dataType: PropTypes.string,
};

// ---------------------------------------------------------------------------
// Type-specific renderers
// ---------------------------------------------------------------------------
function ImageValue({ value }) {
  const [expanded, setExpanded] = useState(false);

  // Handle multiple images (array of URLs)
  const urls = Array.isArray(value)
    ? value
    : typeof value === "string" && value.startsWith("[")
      ? (() => {
          try {
            return JSON.parse(value);
          } catch {
            return [value];
          }
        })()
      : [value];

  return (
    <>
      <Stack direction="row" spacing={1} sx={{ flexWrap: "wrap", gap: 1 }}>
        {urls.map((url, i) => (
          <Box
            key={i}
            component="img"
            src={url}
            alt={`Image ${i + 1}`}
            onClick={() => setExpanded(url)}
            sx={{
              maxWidth: "100%",
              maxHeight: 300,
              borderRadius: "4px",
              cursor: "pointer",
              objectFit: "contain",
              border: 1,
              borderColor: "divider",
              "&:hover": { opacity: 0.85 },
            }}
          />
        ))}
      </Stack>
      <Dialog
        open={!!expanded}
        onClose={() => setExpanded(false)}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 960 } }}
      >
        <Box sx={{ position: "relative" }}>
          <IconButton
            onClick={() => setExpanded(false)}
            sx={{
              position: "absolute",
              top: 8,
              right: 8,
              bgcolor: "background.paper",
            }}
            size="small"
          >
            <Iconify icon="solar:close-linear" />
          </IconButton>
          <Box
            component="img"
            src={expanded}
            alt="Full size"
            sx={{ maxWidth: "90vw", maxHeight: "90vh", display: "block" }}
          />
        </Box>
      </Dialog>
    </>
  );
}

ImageValue.propTypes = {
  value: PropTypes.any,
};

function AudioValue({ value }) {
  const src = typeof value === "string" ? value : value?.url || "";
  if (!src) return <span>—</span>;

  return (
    <Box
      component="audio"
      controls
      src={src}
      sx={{ width: "100%", maxWidth: 500 }}
    >
      Your browser does not support audio.
    </Box>
  );
}

AudioValue.propTypes = {
  value: PropTypes.any,
};

function isSafeUrl(url) {
  try {
    const parsed = new URL(url, window.location.origin);
    return ["https:", "http:", "blob:"].includes(parsed.protocol);
  } catch {
    return false;
  }
}

function DocumentValue({ value }) {
  const src = typeof value === "string" ? value : value?.url || "";
  const name = value?.fileName || value?.documentName || "Document";

  if (!src) return <span>—</span>;

  // PDF — show inline (only safe URLs)
  if (
    (src.includes(".pdf") || src.startsWith("data:application/pdf")) &&
    isSafeUrl(src)
  ) {
    return (
      <Box
        component="iframe"
        src={src}
        title={name}
        sandbox="allow-same-origin"
        sx={{
          width: "100%",
          height: 500,
          border: 1,
          borderColor: "divider",
          borderRadius: "4px",
        }}
      />
    );
  }

  // Other documents — download link
  return (
    <Stack direction="row" spacing={1} alignItems="center">
      <Iconify icon="solar:document-text-linear" width={18} />
      <Typography
        component="a"
        href={src}
        target="_blank"
        rel="noopener noreferrer"
        variant="body2"
        sx={{ color: "primary.main", textDecoration: "underline" }}
      >
        {name}
      </Typography>
    </Stack>
  );
}

DocumentValue.propTypes = {
  value: PropTypes.any,
};

function JsonValue({ value }) {
  const obj =
    typeof value === "string"
      ? (() => {
          try {
            return JSON.parse(value);
          } catch {
            return value;
          }
        })()
      : value;

  if (typeof obj !== "object" || obj === null) {
    return <span>{String(obj)}</span>;
  }

  return (
    <Suspense fallback={<CircularProgress size={16} />}>
      <CustomJsonViewer object={obj} />
    </Suspense>
  );
}

JsonValue.propTypes = {
  value: PropTypes.any,
};

// ---------------------------------------------------------------------------
// ContentSection — wraps a field with title and styled box
// ---------------------------------------------------------------------------
function copyTextForContentValue(value, dataType) {
  const type = (dataType || "").toLowerCase();

  if (type === "boolean") {
    return value === true || value === "true" ? "True" : "False";
  }

  if (value === null || value === undefined) return "";

  if (type === "json" || type === "array") {
    const parsed =
      typeof value === "string"
        ? (() => {
            try {
              return JSON.parse(value);
            } catch {
              return value;
            }
          })()
        : value;
    if (typeof parsed === "object" && parsed !== null) {
      return JSON.stringify(parsed, null, 2);
    }
    return String(parsed);
  }

  if (typeof value === "object") {
    return JSON.stringify(value, null, 2);
  }

  return String(value);
}

function ContentSection({ title, children, dataType, copyValue }) {
  const [copied, setCopied] = useState(false);
  const showCopy = copyValue !== undefined;

  const handleCopy = (e) => {
    e.stopPropagation();
    const text = copyTextForContentValue(copyValue, dataType);
    navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    });
  };

  return (
    <Box sx={{ mb: 2 }}>
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
        <Typography
          variant="caption"
          color="text.secondary"
          fontWeight={600}
          sx={{ textTransform: "none" }}
        >
          {title}
        </Typography>
        {dataType && (
          <Chip
            label={dataType}
            size="small"
            variant="outlined"
            sx={(theme) => neutralChipSx(theme, 18)}
          />
        )}
        <Box sx={{ flex: 1 }} />
        {showCopy && (
          <Tooltip title={copied ? "Copied!" : "Copy"} placement="top">
            <IconButton
              size="small"
              aria-label={`Copy ${title || "content"}`}
              onClick={handleCopy}
            >
              <Iconify
                icon={copied ? "solar:check-linear" : "solar:copy-linear"}
                width={13}
                sx={{ color: copied ? "success.main" : "text.disabled" }}
              />
            </IconButton>
          </Tooltip>
        )}
      </Stack>
      <Box
        sx={{
          bgcolor: "background.neutral",
          borderRadius: "4px",
          p: 2,
          fontSize: 11,
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
          maxHeight: 500,
          overflow: "auto",
        }}
      >
        {children}
      </Box>
    </Box>
  );
}

ContentSection.propTypes = {
  title: PropTypes.string,
  children: PropTypes.node,
  dataType: PropTypes.string,
  copyValue: PropTypes.any,
};

// ---------------------------------------------------------------------------
// Dataset Row Content
// ---------------------------------------------------------------------------
/**
 * What an experiment review asks about: the row's input, the run's answer (or
 * the two answers to compare) and the expected answer. The answers carry the
 * letters of the preference label (A, Tie, B), in the order the server sent:
 * the first is always A, whichever run it is of (blindSides.js).
 */
function ReviewContent({ review, source }) {
  const pairwise = review.mode === "pairwise";
  const candidates = (review.candidates ?? []).map((candidate, i) => ({
    ...candidate,
    side: "AB"[i],
  }));
  return (
    <Stack spacing={2} sx={{ p: 3, overflow: "auto", height: "100%" }}>
      {source?.dataset_name ? (
        <Typography variant="body2" color="text.secondary">
          {`Dataset: ${source.dataset_name} · Row #${source.row_order + 1}`}
        </Typography>
      ) : null}
      <ReviewSection title="Input">
        <Fields values={review.input} />
      </ReviewSection>
      <ReviewSection title={pairwise ? "Which answer is better?" : "Answer"}>
        <Answers candidates={candidates} pairwise={pairwise} bySide />
      </ReviewSection>
      {review.expected == null ? null : (
        <ReviewSection title="Expected">
          <Fields values={review.expected} />
        </ReviewSection>
      )}
    </Stack>
  );
}

ReviewContent.propTypes = {
  review: PropTypes.object.isRequired,
  source: PropTypes.object,
};

function DatasetRowContent({ content }) {
  const fields = content?.fields || {};
  const fieldTypes = content?.field_types || {};
  const datasetName = content?.dataset_name;
  // `row_order` counts from 0, the dataset's table from 1.
  const rowNumber = content?.row_order == null ? null : content.row_order + 1;
  // canonicalKeys strips legacy camelCase aliases
  // adds next to any user-authored snake_case column names so a column
  // like `user_email` doesn't render twice in the annotation panel.
  const keys = canonicalKeys(fields);
  const hasAnyData = keys.length > 0;

  return (
    <Stack spacing={1}>
      {(datasetName || rowNumber != null) && (
        <Typography variant="body2" color="text.secondary">
          {datasetName && `Dataset: ${datasetName}`}
          {datasetName && rowNumber != null && " \u00b7 "}
          {rowNumber != null && `Row #${rowNumber}`}
        </Typography>
      )}
      {hasAnyData && <Divider />}
      {hasAnyData ? (
        keys.map((key) => (
          <ContentSection
            key={key}
            title={key}
            dataType={fieldTypes[key]}
            copyValue={fields[key]}
          >
            <FieldValue value={fields[key]} dataType={fieldTypes[key]} />
          </ContentSection>
        ))
      ) : (
        <Typography color="text.secondary">No row data available.</Typography>
      )}
    </Stack>
  );
}

DatasetRowContent.propTypes = {
  content: PropTypes.object,
};

// ---------------------------------------------------------------------------
// Trace Content
// ---------------------------------------------------------------------------
function TraceContent({ content }) {
  const hasUnavailableSide =
    knownUnavailableSides(content.content_unavailable).length > 0;
  return (
    <Stack spacing={1}>
      {content.name && (
        <Typography variant="subtitle2">{content.name}</Typography>
      )}
      {hasUnavailableSide && (
        <Box>
          <ContentUnavailableChip
            sides={content.content_unavailable}
            subject="trace"
          />
        </Box>
      )}
      <Divider />
      <ContentSection title="Input" copyValue={content.input}>
        <FieldValue value={content.input} />
      </ContentSection>
      <ContentSection title="Output" copyValue={content.output}>
        <FieldValue value={content.output} />
      </ContentSection>
      {content.metadata && Object.keys(content.metadata).length > 0 && (
        <ContentSection
          title="Metadata"
          dataType="json"
          copyValue={content.metadata}
        >
          <FieldValue value={content.metadata} dataType="json" />
        </ContentSection>
      )}
    </Stack>
  );
}

TraceContent.propTypes = {
  content: PropTypes.object,
};

// ---------------------------------------------------------------------------
// Span Content
// ---------------------------------------------------------------------------
function SpanContent({ content }) {
  return (
    <Stack spacing={1}>
      <Stack direction="row" spacing={1} alignItems="center">
        {content.name && (
          <Typography variant="subtitle2">{content.name}</Typography>
        )}
        {content.observation_type && (
          <Chip
            label={content.observation_type}
            size="small"
            variant="outlined"
          />
        )}
        <ContentUnavailableChip sides={content.content_unavailable} />
      </Stack>
      <Divider />
      <ContentSection title="Input" copyValue={content.input}>
        <FieldValue value={content.input} />
      </ContentSection>
      <ContentSection title="Output" copyValue={content.output}>
        <FieldValue value={content.output} />
      </ContentSection>
    </Stack>
  );
}

SpanContent.propTypes = {
  content: PropTypes.object,
};

// ---------------------------------------------------------------------------
// Prototype Content
// ---------------------------------------------------------------------------
function PrototypeContent({ content }) {
  return (
    <Stack spacing={1}>
      {content.name && (
        <Typography variant="subtitle2">{content.name}</Typography>
      )}
      {content.model && (
        <Typography variant="body2" color="text.secondary">
          Model: {content.model}
        </Typography>
      )}
      <Divider />
      <ContentSection title="Prompt" copyValue={content.prompt}>
        <FieldValue value={content.prompt} />
      </ContentSection>
      <ContentSection title="Response" copyValue={content.response}>
        <FieldValue value={content.response} />
      </ContentSection>
    </Stack>
  );
}

PrototypeContent.propTypes = {
  content: PropTypes.object,
};

// ---------------------------------------------------------------------------
// Simulation Content — voice calls reuse VoiceDetailDrawerV2 so simulation
// queue items stay aligned with the main voice drawer. Chat simulations keep
// the chat detail layout below.
// ---------------------------------------------------------------------------
function CallContent({ content }) {
  return (
    <Stack spacing={1}>
      <Stack direction="row" spacing={1}>
        {content.simulation_call_type && (
          <Chip label={content.simulation_call_type} size="small" />
        )}
        {content.status && (
          <Chip label={content.status} size="small" variant="outlined" />
        )}
      </Stack>
      <Divider />
      <ContentSection title="Input">
        <FieldValue value={content.input} />
      </ContentSection>
      <ContentSection title="Output">
        <FieldValue value={content.output} />
      </ContentSection>
    </Stack>
  );
}

CallContent.propTypes = {
  content: PropTypes.object.isRequired,
};

function SimulationContent({ content, hideAnnotationTab = false }) {
  const callId = content?.call_id;

  const { data: callData, isLoading } = useQuery({
    queryKey: ["call-execution-detail", callId],
    queryFn: () => axios.get(endpoints.testExecutions.callDetail(callId)),
    select: (d) => d.data,
    enabled: !!callId,
  });

  if (isLoading) {
    return (
      <Box sx={{ p: 3, py: 4, overflow: "auto", height: "100%" }}>
        <LinearProgress />
      </Box>
    );
  }

  // Fallback to minimal view if call data fetch fails
  if (!callData) {
    return (
      <Box sx={{ p: 3, overflow: "auto", height: "100%" }}>
        <CallContent content={content} />
      </Box>
    );
  }

  // Shape data to match the drawer component expectations
  const simulationCallType = callData.simulation_call_type;
  const drawerData = {
    module: "simulate",
    id: callId,
    call_execution_id: callId,
    test_execution_id: callData.test_execution_id,
    trace_id: callData.trace_id || callData.trace_details?.trace_id,
    project_id: callData.project_id || content?.project_id,
    status: callData.status || callData.overall_status,
    simulationCallType,
    simulation_call_type: simulationCallType,
    callType: callData.call_type,
    call_type: callData.call_type,
    timestamp: callData.timestamp || callData.started_at,
    duration: callData.duration ?? callData.duration_seconds,
    duration_seconds: callData.duration_seconds ?? callData.duration,
    scenario: callData.scenario || callData.scenario_name,
    scenarioId: callData.scenario_id,
    scenario_id: callData.scenario_id,
    scenario_graph: callData.scenario_graph || {},
    scenario_graph_id: callData.scenario_graph_id,
    scenario_columns: callData.scenario_columns || {},
    scenarioColumns: callData.scenario_columns || {},
    customerName: callData.customer_name,
    customer_name: callData.customer_name,
    phoneNumber: callData.phone_number,
    phone_number: callData.phone_number,
    endedReason: callData.ended_reason,
    ended_reason: callData.ended_reason,
    overallScore: callData.overall_score,
    overall_score: callData.overall_score,
    transcript: callData.transcripts || callData.transcript || [],
    recordings: callData.recordings,
    recording: callData.recording,
    recording_url: callData.recording_url,
    audioUrl: callData.recording_url || callData.stereo_recording_url,
    audio_url: callData.audio_url ?? callData.recording_url,
    agentName: callData.agent_definition_used_name,
    simulatorName: callData.simulator_agent_name,
    callSummary: callData.call_summary,
    call_summary: callData.call_summary,
    customerLatencyMetrics: callData.customer_latency_metrics,
    customer_latency_metrics: callData.customer_latency_metrics,
    customerCostBreakdown: callData.customer_cost_breakdown,
    customer_cost_breakdown: callData.customer_cost_breakdown,
    evalMetrics: callData.eval_outputs || callData.eval_metrics || {},
    eval_metrics: callData.eval_metrics,
    eval_outputs: callData.eval_outputs,
    overallStatus: callData.overall_status || callData.status,
    sessionId: callData.session_id,
    session_id: callData.session_id,
    serviceProviderCallId: callData.service_provider_call_id,
    service_provider_call_id: callData.service_provider_call_id,
    customerCallId: callData.customer_call_id,
    customer_call_id: callData.customer_call_id,
    provider: callData.provider,
    attributes: callData.attributes,
    trace_details: callData.trace_details,
    observation_span: callData.observation_span || [],
    turn_count: callData.turn_count,
    talk_ratio: callData.talk_ratio,
    agent_talk_percentage: callData.agent_talk_percentage,
    avg_agent_latency_ms:
      callData.avg_agent_latency_ms ?? callData.avg_agent_latency,
    user_wpm: callData.user_wpm,
    bot_wpm: callData.bot_wpm,
    user_interruption_count: callData.user_interruption_count,
    ai_interruption_count: callData.ai_interruption_count,
  };

  const isVoice = simulationCallType !== AGENT_TYPES.CHAT;

  if (isVoice) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          flex: 1,
          minWidth: 0,
          minHeight: 0,
          width: "100%",
          height: "100%",
        }}
      >
        <VoiceDetailDrawerV2
          data={drawerData}
          onClose={() => {}}
          hasPrev={false}
          hasNext={false}
          scenarioId={drawerData.scenarioId}
          hiddenActionIds={ANNOTATION_WORKSPACE_HIDDEN_VOICE_ACTION_IDS}
          hideAnnotationTab={hideAnnotationTab}
          embedded
        />
      </Box>
    );
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        minWidth: 0,
        minHeight: 0,
        width: "100%",
        height: "100%",
      }}
    >
      <ChatDetailDrawerV2
        data={drawerData}
        onClose={() => {}}
        hasPrev={false}
        hasNext={false}
        scenarioId={drawerData.scenarioId}
        hideAnnotationTab={hideAnnotationTab}
        embedded
      />
    </Box>
  );
}

SimulationContent.propTypes = {
  content: PropTypes.object,
  hideAnnotationTab: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// Session Content — fetches session traces and renders SessionHistory
// ---------------------------------------------------------------------------
function SessionContent({ content }) {
  const sessionId = content?.session_id;

  const {
    data: tracePages,
    isLoading,
    fetchNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery({
    queryKey: ["annotation-session-traces", sessionId],
    queryFn: ({ pageParam }) =>
      axios.get(`${endpoints.project.traceSession}${sessionId}/`, {
        params: { page_number: pageParam, page_size: 10 },
      }),
    getNextPageParam: (page, _, pageParams) =>
      page.data?.result?.next ? pageParams + 1 : null,
    initialPageParam: 0,
    enabled: Boolean(sessionId),
  });

  const scrollRef = useScrollEnd(() => {
    if (!isFetchingNextPage && !isLoading) {
      fetchNextPage();
    }
  }, [isFetchingNextPage, isLoading]);

  const sessionMetadata = tracePages?.pages[0]?.data?.result?.session_metadata;
  const traceDetail =
    tracePages?.pages?.reduce(
      (acc, page) => [...acc, ...(page.data?.result?.response || [])],
      [],
    ) || [];

  if (!sessionId) {
    return (
      <Typography color="text.secondary">No session data available.</Typography>
    );
  }

  return (
    <Stack spacing={1.5} sx={{ height: "100%", minWidth: 0 }}>
      {/* Session metadata chips */}
      {sessionMetadata && (
        <Stack direction="row" spacing={1} sx={{ flexWrap: "wrap", gap: 0.5 }}>
          {sessionMetadata.duration != null && (
            <Chip
              size="small"
              icon={<Iconify icon="solar:clock-circle-linear" width={13} />}
              label={`Duration: ${formatMs(sessionMetadata.duration * 1000)}`}
              variant="outlined"
            />
          )}
          {sessionMetadata.total_cost != null && (
            <Chip
              size="small"
              label={`Cost: ${sessionMetadata.total_cost}`}
              variant="outlined"
            />
          )}
          {sessionMetadata.total_traces != null && (
            <Chip
              size="small"
              label={`Traces: ${sessionMetadata.total_traces}`}
              variant="outlined"
            />
          )}
        </Stack>
      )}

      <Divider />

      {/* Session conversation history — same UI as TracesDrawer */}
      <Box
        ref={scrollRef}
        sx={{ flex: 1, minWidth: 0, overflowY: "auto", overflowX: "hidden" }}
      >
        <SessionHistory
          traceDetail={traceDetail}
          loading={isLoading}
          isFetchingNextPage={isFetchingNextPage}
          activeSessionId={sessionId}
        />
      </Box>
    </Stack>
  );
}

SessionContent.propTypes = {
  content: PropTypes.object,
};

// ---------------------------------------------------------------------------
// Pair Content — the two sources of a pairwise item. Side by side shows what
// each holds; A or B alone opens the source's own view, with every span, event
// or recording. Those views take the whole panel, so only one is open at once.
// ---------------------------------------------------------------------------
const PAIR_SIDES = [
  { letter: "A", key: "source_a" },
  { letter: "B", key: "source_b" },
];
const PAIR_SIDE_CONTENT = {
  dataset_row: DatasetRowContent,
  trace: TraceContent,
  observation_span: SpanContent,
  prototype_run: PrototypeContent,
  trace_session: SessionContent,
  call_execution: CallContent,
};

function PairSide({ letter, source }) {
  const sourceType = source?.source_type || source?.type;
  const Content = PAIR_SIDE_CONTENT[sourceType];
  const unreadable = source?.deleted
    ? "Source item has been deleted."
    : source?.error || (!Content && "This source cannot be shown.");
  return (
    <Box
      component="section"
      aria-label={`Source ${letter}`}
      sx={{
        flex: 1,
        minWidth: 0,
        minHeight: 0,
        p: 2,
        overflow: "auto",
        "& + &": {
          borderLeft: { xs: 0, md: "1px solid" },
          borderTop: { xs: "1px solid", md: 0 },
          borderColor: "divider",
        },
      }}
    >
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 1 }}>
        <Typography variant="subtitle1">{letter}</Typography>
        <Chip
          label={SOURCE_LABELS[sourceType] || "Source"}
          size="small"
          variant="outlined"
          sx={(theme) => neutralChipSx(theme)}
        />
      </Stack>
      {unreadable ? (
        <Typography color="text.secondary">{unreadable}</Typography>
      ) : (
        <Content content={source} />
      )}
    </Box>
  );
}

PairSide.propTypes = {
  letter: PropTypes.string.isRequired,
  source: PropTypes.object,
};

function PairContent({ content }) {
  const [view, setView] = useState("both");
  const single = PAIR_SIDES.find(({ key }) => key === view);
  const source = single && content?.[single.key];

  return (
    <Box
      sx={{
        height: "100%",
        minHeight: 0,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
      }}
    >
      <Box sx={{ px: 2, py: 1, flexShrink: 0 }}>
        <ToggleButtonGroup
          exclusive
          size="small"
          value={view}
          onChange={(_, next) => next && setView(next)}
          aria-label="Compare sources"
        >
          <ToggleButton value="both">Side by side</ToggleButton>
          {PAIR_SIDES.map(({ letter, key }) => (
            <ToggleButton key={key} value={key}>
              Only {letter}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
      </Box>
      <Divider />
      {single ? (
        <Box
          component="section"
          aria-label={`Source ${single.letter}`}
          sx={{ flex: 1, minHeight: 0 }}
        >
          <ContentPanel
            key={`${single.key}:${source?.source_id}`}
            item={{ source_type: source?.source_type, source_content: source }}
          />
        </Box>
      ) : (
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            display: "flex",
            flexDirection: { xs: "column", md: "row" },
          }}
        >
          {PAIR_SIDES.map(({ letter, key }) => (
            <PairSide
              key={`${key}:${content?.[key]?.source_id}`}
              letter={letter}
              source={content?.[key]}
            />
          ))}
        </Box>
      )}
    </Box>
  );
}

PairContent.propTypes = {
  content: PropTypes.object,
};
