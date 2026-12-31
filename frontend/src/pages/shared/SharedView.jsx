import EmptyState from "src/components/empty-state";
import React, { useState, useCallback, useMemo } from "react";
import { useParams } from "react-router";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  Divider,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import { Helmet } from "react-helmet-async";
import { enqueueSnackbar } from "notistack";
import { useResolveSharedLink } from "src/api/shared-links";
import TraceTreeV2 from "src/components/traceDetail/TraceTreeV2";
import SpanDetailPane from "src/components/traceDetail/SpanDetailPane";
import { useAuthContext } from "src/auth/hooks";
import {
  formatLatency,
  formatTokenCount,
  formatCost,
} from "src/sections/projects/LLMTracing/formatters";
import Iconify from "src/components/iconify";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import { Head, Ic, Tile } from "src/sections/auth/signal/parts";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { copyToClipboard } from "src/utils/utils";
import SharedVoiceView from "./SharedVoiceView";
import SharedSimulationCallView from "./SharedSimulationCallView";
import SharedErrorIssueView from "./SharedErrorIssueView";
import SharedSessionView from "./SharedSessionView";
import { isVoiceCall, simulationCallKind } from "./sharedViewHelpers";
import SharedDatasetView from "./SharedDatasetView";
import ContentSkeleton from "src/components/content-skeleton";

function getSpan(entry) {
  return entry?.observation_span || entry?.observationSpan || {};
}

// The span's annotations as a restricted link's trace read returned them,
// through the link. Never the viewer's own session: a viewer from another
// organization would get their own (empty) scope instead of the sharer's
// annotations. A public link's read carries none, so this is undefined.
function getSharedAnnotations(entry) {
  const block = entry?.shared_annotations || entry?.sharedAnnotations;
  if (!block) return undefined;
  return {
    scores: Array.isArray(block.scores) ? block.scores : [],
    spanNotes: Array.isArray(block.span_notes) ? block.span_notes : [],
  };
}

const SHARED_LINK_ERROR_COPY = {
  401: "Sign in with an account that has access to view this.",
  403: "Ask the person who shared this to add your email.",
  404: "This link doesn't exist or the item was deleted.",
  410: "This link was revoked or has expired.",
  413: "This trace has more spans than a shared link can open.",
};

export default function SharedView() {
  const { token } = useParams();
  const { authenticated, loading: authLoading } = useAuthContext();
  const [selectedSpanId, setSelectedSpanId] = useState(null);
  const [leftPanelWidth, setLeftPanelWidth] = useState(35);

  // Resolve token → resource metadata
  const {
    data: shared,
    isLoading: resolving,
    isError,
    error,
  } = useResolveSharedLink(token);

  const resourceType = shared?.resourceType || shared?.resource_type;
  const resourceId = shared?.resourceId || shared?.resource_id;
  const resourceData = shared?.data;

  const isTrace = resourceType === "trace";
  // Voice calls are stored server-side as traces, so the resource_type is
  // still "trace" — we dispatch on the actual payload shape (presence of a
  // conversation-type span or top-level voice fields).
  const isVoice = useMemo(
    () => isTrace && isVoiceCall(resourceData),
    [isTrace, resourceData],
  );
  const isCallExecution = resourceType === "call_execution";
  const isErrorIssue = resourceType === "error_feed_issue";
  const isSession = resourceType === "session";
  // A shared call resolves to the same payload as the in-app call detail.
  const sharedCall = isCallExecution ? resourceData || null : null;
  const isChatCall =
    isCallExecution && simulationCallKind(sharedCall) === "chat";
  const isVoiceView = isVoice || (isCallExecution && !isChatCall);

  // For traces, the resolve endpoint returns full span tree in data
  const spans =
    resourceData?.observationSpans || resourceData?.observation_spans;
  const summary = resourceData?.summary;
  // A trace too large for the full read comes through its link with its
  // spans only: no evaluations, no annotations, a span count as its summary.
  const detailLimited =
    isTrace &&
    Boolean(resourceData?.detail_limited || resourceData?.detailLimited);
  // A link serves a bounded number of spans, the earliest of a longer trace.
  const spansTruncated =
    isTrace &&
    Boolean(resourceData?.spans_truncated || resourceData?.spansTruncated);

  const selectedSpanData = useMemo(() => {
    if (!selectedSpanId || !spans) return null;
    function find(entries) {
      for (const entry of entries) {
        const span = getSpan(entry);
        if (span?.id === selectedSpanId) return entry;
        if (entry.children?.length) {
          const found = find(entry.children);
          if (found) return found;
        }
      }
      return null;
    }
    return find(spans);
  }, [selectedSpanId, spans]);

  const selectedSpanAnnotations = useMemo(
    () => getSharedAnnotations(selectedSpanData),
    [selectedSpanData],
  );

  const handleSelectSpan = useCallback((spanId) => {
    setSelectedSpanId((prev) => (prev === spanId ? null : spanId));
  }, []);

  const handleDragStart = useCallback(
    (e) => {
      e.preventDefault();
      const startX = e.clientX;
      const startWidth = leftPanelWidth;
      const container = e.target.closest("[data-shared-content]");
      if (!container) return;
      const containerWidth = container.offsetWidth;
      const onMouseMove = (moveEvent) => {
        const diff = moveEvent.clientX - startX;
        setLeftPanelWidth(
          Math.min(
            70,
            Math.max(20, startWidth + (diff / containerWidth) * 100),
          ),
        );
      };
      const onMouseUp = () => {
        document.removeEventListener("mousemove", onMouseMove);
        document.removeEventListener("mouseup", onMouseUp);
      };
      document.addEventListener("mousemove", onMouseMove);
      document.addEventListener("mouseup", onMouseUp);
    },
    [leftPanelWidth],
  );

  // The header shows the whole id; this copies it, with the same "Copied"
  // note as the span id's copy button in the pane below.
  const handleCopyId = useCallback(async () => {
    if (await copyToClipboard(resourceId)) {
      enqueueSnackbar("Copied", { variant: "info", autoHideDuration: 1500 });
    }
  }, [resourceId]);

  const isLoading = resolving;

  // Error states
  if (isError) {
    // The axios interceptor rejects with { ...body, statusCode }, not an
    // axios error. Server text is never shown, only fixed copy per status.
    const status = error?.statusCode ?? error?.response?.status;
    // A dataset link's rows have a size limit of their own.
    const largeRows = status === 413 && error?.code === "request_too_large";
    return (
      <>
        <Helmet>
          <title>Shared Link</title>
        </Helmet>
        <AuthSignalLayout mode="login" stepKey={`shared-${status}`}>
          <Tile>
            {status === 401
              ? Ic.lock(20)
              : status === 403
                ? Ic.shield(20)
                : Ic.link(20)}
          </Tile>
          <Head
            title={
              {
                401: "Sign in required",
                403: "Access denied",
                410: "Link expired",
                413: largeRows ? "Rows too large" : "Trace too large",
                404: "Link not found",
              }[status] || "Something went wrong"
            }
            sub={
              largeRows
                ? "These rows are too large for a shared link."
                : SHARED_LINK_ERROR_COPY[status] ?? "Try again in a moment."
            }
          />
          {status === 401 && (
            <a
              className="sg-btn primary"
              href={`/auth/jwt/login?returnTo=${encodeURIComponent(window.location.pathname)}`}
            >
              Sign in to continue
            </a>
          )}
        </AuthSignalLayout>
      </>
    );
  }

  // W4-6: a public dataset link (no app chrome, read-only).
  if (resourceType === "dataset" && resourceData)
    return <SharedDatasetView token={token} shared={shared} />;

  return (
    <>
      <Helmet>
        <title>
          {isVoiceView
            ? `Shared Voice Call — ${resourceId?.substring(0, 8) || "..."}`
            : isChatCall
              ? `Shared Chat — ${resourceId?.substring(0, 8) || "..."}`
              : isErrorIssue
                ? `Shared Issue — ${resourceData?.issue?.row?.error?.name || resourceId || "..."}`
                : resourceType === "session"
                  ? `Shared Session — ${resourceId?.substring(0, 8) || "..."}`
                  : isTrace
                    ? `Shared Trace — ${resourceId?.substring(0, 8) || "..."}`
                    : resourceType === "dashboard"
                      ? resourceData?.name
                        ? `Shared Dashboard — ${resourceData.name}`
                        : "Shared Dashboard"
                      : resourceType === "project"
                        ? `Shared Project — ${resourceData?.name || resourceId?.substring(0, 8) || "..."}`
                        : "Shared Resource"}
        </title>
      </Helmet>

      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100vh",
          bgcolor: "background.paper",
        }}
      >
        {/* Header bar */}
        <Box
          sx={{
            px: 2,
            py: 1.5,
            bgcolor: "background.default",
            borderBottom: "1px solid",
            borderColor: "divider",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 2,
            flexShrink: 0,
          }}
        >
          {/* minWidth 0 lets a long id give way (ellipsis) before the title
              or View only does; a short one shows whole. */}
          <Box
            sx={{ display: "flex", alignItems: "center", gap: 1, minWidth: 0 }}
          >
            <Iconify
              icon={
                isVoiceView
                  ? "solar:phone-linear"
                  : isChatCall
                    ? "solar:chat-round-line-linear"
                    : isErrorIssue
                      ? "solar:bug-linear"
                      : resourceType === "dashboard"
                        ? "solar:widget-4-linear"
                        : resourceType === "project"
                          ? "solar:folder-linear"
                          : "solar:share-linear"
              }
              width={20}
              sx={{ color: "primary.main", flexShrink: 0 }}
            />
            <Typography
              sx={{
                fontSize: 11,
                fontWeight: 600,
                color: "text.primary",
                flexShrink: 0,
              }}
            >
              {isVoiceView
                ? "Shared voice call"
                : isChatCall
                  ? "Shared chat"
                  : isErrorIssue
                    ? "Shared issue"
                    : resourceType === "dashboard"
                      ? "Shared dashboard"
                      : resourceType === "project"
                        ? "Shared project"
                        : `Shared ${resourceType || "resource"}`}
            </Typography>
            {resourceId && resourceType !== "dashboard" && (
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 0.25,
                  minWidth: 0,
                }}
              >
                <Typography
                  noWrap
                  title={resourceId}
                  sx={{
                    fontSize: 11,
                    fontFamily: "monospace",
                    color: "text.secondary",
                  }}
                >
                  {resourceId}
                </Typography>
                <CustomTooltip
                  show
                  size="small"
                  placement="top"
                  title="Copy ID"
                >
                  <IconButton
                    size="small"
                    aria-label="Copy ID"
                    onClick={handleCopyId}
                    sx={{ p: 0.25, flexShrink: 0, color: "text.secondary" }}
                  >
                    <Iconify icon="solar:copy-linear" width={13} />
                  </IconButton>
                </CustomTooltip>
              </Box>
            )}
          </Box>
          <Typography
            sx={{
              fontSize: 10,
              color: "text.secondary",
              whiteSpace: "nowrap",
              flexShrink: 0,
            }}
          >
            View only
          </Typography>
        </Box>

        {(detailLimited || spansTruncated) && !isLoading && (
          <Typography
            sx={{
              px: 2,
              py: 1,
              fontSize: 11,
              color: "text.secondary",
              bgcolor: "background.default",
              borderBottom: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            {spansTruncated
              ? "This trace is long, so this link shows only its first spans."
              : "This trace is large, so evaluations and annotations are not included on this link."}
          </Typography>
        )}

        {/* Content */}
        {isLoading ? (
          <Box
            sx={{
              flex: 1,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
            }}
          >
            <ContentSkeleton variant="panel" />
          </Box>
        ) : isSession ? (
          <SharedSessionView token={token} data={resourceData || {}} />
        ) : isErrorIssue ? (
          <SharedErrorIssueView token={token} data={resourceData} />
        ) : isCallExecution ? (
          <SharedSimulationCallView call={sharedCall} />
        ) : isVoice ? (
          /* Voice call view — transcript + audio player, read-only */
          <SharedVoiceView resourceData={resourceData} />
        ) : isTrace ? (
          /* Trace view */
          <Box
            data-shared-content
            sx={{ flex: 1, display: "flex", overflow: "hidden" }}
          >
            {/* Left: Tree */}
            <Box
              sx={{
                width: `${leftPanelWidth}%`,
                display: "flex",
                flexDirection: "column",
                overflow: "hidden",
                borderRight: "1px solid",
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              {/* The page has no sidebar, so this pane meets the window's
                  left edge. The tree's toolbar and rows inset themselves
                  8 px; 8 px more puts the Trace Tree label and Search box
                  on the header's 16 px gutter. */}
              <Box sx={{ flex: 1, overflow: "auto", pl: 1 }}>
                <TraceTreeV2
                  spans={spans}
                  selectedSpanId={selectedSpanId}
                  onSelectSpan={handleSelectSpan}
                />
              </Box>
            </Box>

            {/* Divider */}
            <Box
              onMouseDown={handleDragStart}
              sx={{
                width: 8,
                cursor: "col-resize",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                flexShrink: 0,
                "&:hover .dots": { opacity: 1 },
              }}
            >
              <Box
                className="dots"
                sx={{
                  display: "flex",
                  flexDirection: "column",
                  gap: "3px",
                  opacity: 0.4,
                  transition: "opacity 150ms",
                }}
              >
                {[0, 1, 2, 3, 4, 5].map((i) => (
                  <Box
                    key={i}
                    sx={{
                      width: 3,
                      height: 3,
                      borderRadius: "50%",
                      bgcolor: "text.disabled",
                    }}
                  />
                ))}
              </Box>
            </Box>

            {/* Right: Span detail */}
            <Box
              sx={{
                flex: 1,
                overflow: "auto",
                display: "flex",
                flexDirection: "column",
              }}
            >
              {selectedSpanData ? (
                <SpanDetailPane
                  entry={selectedSpanData}
                  onClose={() => setSelectedSpanId(null)}
                  readOnly
                  annotationsUnavailable={!authenticated}
                  annotationsPending={Boolean(authLoading)}
                  sharedAnnotations={selectedSpanAnnotations}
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
                  <Iconify
                    icon="solar:cursor-linear"
                    width={36}
                    sx={{ mb: 1, opacity: 0.5 }}
                  />
                  <Typography variant="body2" fontSize={11}>
                    Select a span to view details
                  </Typography>
                  {summary && (
                    <Box
                      sx={{
                        mt: 2,
                        display: "flex",
                        justifyContent: "center",
                        gap: 3,
                      }}
                    >
                      <Typography variant="caption">
                        {summary.total_spans} spans
                      </Typography>
                      {/* A total that is missing or null is unknown: left out,
                          while a zero is still shown. */}
                      {summary.total_duration_ms != null && (
                        <Typography variant="caption">
                          {formatLatency(summary.total_duration_ms)}
                        </Typography>
                      )}
                      {summary.total_tokens != null && (
                        <Typography variant="caption">
                          {formatTokenCount(summary.total_tokens)} tokens
                        </Typography>
                      )}
                      {summary.total_cost != null && (
                        <Typography variant="caption">
                          {formatCost(summary.total_cost)}
                        </Typography>
                      )}
                    </Box>
                  )}
                </Box>
              )}
            </Box>
          </Box>
        ) : resourceType === "dashboard" ? (
          <SharedDashboardView dashboard={resourceData} />
        ) : resourceType === "project" ? (
          <SharedProjectView
            project={resourceData}
            authenticated={Boolean(authenticated)}
          />
        ) : (
          /* Unsupported resource type — keep a bounded debug payload visible. */
          <Box sx={{ flex: 1, p: 3, overflow: "auto" }}>
            <Alert severity="info" sx={{ mb: 2 }}>
              Viewing shared {resourceType}
            </Alert>
            <pre
              style={{
                fontSize: 11,
                fontFamily: "monospace",
                whiteSpace: "pre-wrap",
              }}
            >
              {JSON.stringify(shared?.data, null, 2)}
            </pre>
          </Box>
        )}
      </Box>
    </>
  );
}

function SharedProjectView({ project, authenticated = false }) {
  const projectUrl = authenticated ? project?.url_path || null : null;
  const traceType = project?.trace_type || "project";
  const modelType = project?.model_type || null;

  return (
    <Box
      sx={{
        flex: 1,
        overflow: "auto",
        bgcolor: "background.default",
      }}
    >
      <Box sx={{ maxWidth: 900, mx: "auto", px: { xs: 2, md: 4 }, py: 4 }}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          spacing={2}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          sx={{ mb: 3 }}
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography
              component="h1"
              sx={{
                fontSize: { xs: 22, md: 28 },
                fontWeight: 600,
                color: "text.primary",
                wordBreak: "break-word",
              }}
            >
              {project?.name || "Untitled project"}
            </Typography>
            <Stack
              direction="row"
              spacing={1}
              useFlexGap
              flexWrap="wrap"
              sx={{ mt: 1 }}
            >
              <Chip size="small" label={traceType} />
              {modelType && (
                <Chip size="small" variant="outlined" label={modelType} />
              )}
            </Stack>
          </Box>
          {projectUrl && (
            <Button
              href={projectUrl}
              variant="contained"
              startIcon={
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              }
              sx={{ flexShrink: 0 }}
            >
              Open project
            </Button>
          )}
        </Stack>

        <Box
          sx={{
            bgcolor: "background.paper",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            overflow: "hidden",
          }}
        >
          <Box sx={{ p: 2.5 }}>
            <Typography
              sx={{ fontSize: 11, fontWeight: 600, color: "text.primary" }}
            >
              Project details
            </Typography>
          </Box>
          <Divider />
          <Box
            sx={{
              p: 2.5,
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                sm: "repeat(2, minmax(0, 1fr))",
              },
              gap: 2,
            }}
          >
            <WidgetStat label="Project ID" value={project?.id || "—"} />
            <WidgetStat label="Workspace" value={project?.workspace || "—"} />
            <WidgetStat label="Created" value={project?.created_at || "—"} />
            <WidgetStat label="Updated" value={project?.updated_at || "—"} />
          </Box>
        </Box>
      </Box>
    </Box>
  );
}

function SharedDashboardView({ dashboard }) {
  const widgets = dashboard?.widgets || [];
  const widgetCount = dashboard?.widget_count ?? widgets.length;

  return (
    <Box
      sx={{
        flex: 1,
        overflow: "auto",
        bgcolor: "background.default",
      }}
    >
      <Box sx={{ maxWidth: 1200, mx: "auto", px: { xs: 2, md: 4 }, py: 3 }}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          spacing={2}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          sx={{ mb: 3 }}
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography
              component="h1"
              sx={{
                fontSize: { xs: 22, md: 28 },
                fontWeight: 600,
                color: "text.primary",
                wordBreak: "break-word",
              }}
            >
              {dashboard?.name || "Untitled dashboard"}
            </Typography>
            {dashboard?.description && (
              <Typography
                sx={{
                  mt: 0.75,
                  fontSize: 11,
                  color: "text.secondary",
                  maxWidth: 760,
                }}
              >
                {dashboard.description}
              </Typography>
            )}
          </Box>
          <Chip
            size="small"
            variant="outlined"
            icon={<Iconify icon="solar:widget-4-linear" width={14} />}
            label={`${widgetCount} ${widgetCount === 1 ? "widget" : "widgets"}`}
            sx={{ flexShrink: 0 }}
          />
        </Stack>

        {widgets.length ? (
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                md: "repeat(2, minmax(0, 1fr))",
              },
              gap: 2,
            }}
          >
            {widgets.map((widget, index) => (
              <DashboardWidgetPreview
                key={`${widget.name || "widget"}-${index}`}
                widget={widget}
              />
            ))}
          </Box>
        ) : (
          <EmptyState
            icon="solar:widget-4-linear"
            title="No widgets yet"
            description="This dashboard has no widgets."
            sx={{
              pt: 6,
              pb: 6,
              bgcolor: "background.paper",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
            }}
          />
        )}
      </Box>
    </Box>
  );
}

function DashboardWidgetPreview({ widget }) {
  const chartType = widget?.chart_config?.chart_type || "chart";
  const metrics = Array.isArray(widget?.query_config?.metrics)
    ? widget.query_config.metrics
    : [];
  const timeRange =
    widget?.query_config?.time_range?.preset ||
    widget?.query_config?.timeRange?.preset ||
    null;

  return (
    <Box
      sx={{
        bgcolor: "background.paper",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        minHeight: 220,
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
      }}
    >
      <Box sx={{ p: 2 }}>
        <Stack
          direction="row"
          spacing={1.5}
          alignItems="flex-start"
          justifyContent="space-between"
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography
              sx={{
                fontSize: 11,
                fontWeight: 600,
                color: "text.primary",
                wordBreak: "break-word",
              }}
            >
              {widget?.name || "Untitled widget"}
            </Typography>
            {widget?.description && (
              <Typography
                sx={{
                  mt: 0.5,
                  fontSize: 11,
                  color: "text.secondary",
                  wordBreak: "break-word",
                }}
              >
                {widget.description}
              </Typography>
            )}
          </Box>
          <Chip size="small" label={chartTypeLabel(chartType)} />
        </Stack>
      </Box>

      <Divider />

      <Box
        sx={{
          p: 2,
          display: "grid",
          gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
          gap: 1,
        }}
      >
        <WidgetStat label="Width" value={widget?.width ?? "—"} />
        <WidgetStat label="Height" value={widget?.height ?? "—"} />
        <WidgetStat label="Range" value={timeRange || "—"} />
      </Box>

      <Box sx={{ px: 2, pb: 2, flex: 1 }}>
        <Typography
          sx={{
            mb: 1,
            fontSize: 10,
            fontWeight: 600,
            color: "text.secondary",
            textTransform: "none",
          }}
        >
          Metrics
        </Typography>
        {metrics.length ? (
          <Stack direction="row" spacing={1} useFlexGap flexWrap="wrap">
            {metrics.map((metric, index) => (
              <Chip
                key={`${metric.name || metric.id || "metric"}-${index}`}
                size="small"
                variant="outlined"
                label={metricLabel(metric)}
              />
            ))}
          </Stack>
        ) : (
          <Typography sx={{ fontSize: 11, color: "text.disabled" }}>
            No metrics configured
          </Typography>
        )}
      </Box>
    </Box>
  );
}

function WidgetStat({ label, value }) {
  return (
    <Box>
      <Typography
        sx={{
          fontSize: 10,
          fontWeight: 600,
          color: "text.disabled",
          textTransform: "none",
        }}
      >
        {label}
      </Typography>
      <Typography
        sx={{
          fontSize: 11,
          fontWeight: 600,
          color: "text.primary",
          wordBreak: "break-word",
        }}
      >
        {value}
      </Typography>
    </Box>
  );
}

function chartTypeLabel(value) {
  const normalized = String(value || "chart")
    .trim()
    .toLowerCase();
  if (normalized === "distribution") return "Distribution";
  return normalized.replaceAll("_", " ");
}

function metricLabel(metric) {
  const name =
    metric.display_name || metric.displayName || metric.name || metric.id;
  const aggregation = metric.aggregation;
  return aggregation ? `${aggregation} ${name}` : name;
}

const dashboardWidgetShape = PropTypes.shape({
  id: PropTypes.string,
  name: PropTypes.string,
  description: PropTypes.string,
  width: PropTypes.number,
  height: PropTypes.number,
  query_config: PropTypes.shape({
    metrics: PropTypes.arrayOf(
      PropTypes.shape({
        id: PropTypes.string,
        name: PropTypes.string,
        display_name: PropTypes.string,
        displayName: PropTypes.string,
        aggregation: PropTypes.string,
      }),
    ),
    time_range: PropTypes.shape({
      preset: PropTypes.string,
    }),
    timeRange: PropTypes.shape({
      preset: PropTypes.string,
    }),
  }),
  chart_config: PropTypes.shape({
    chart_type: PropTypes.string,
  }),
});

SharedProjectView.propTypes = {
  authenticated: PropTypes.bool,
  project: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    trace_type: PropTypes.string,
    model_type: PropTypes.string,
    workspace: PropTypes.string,
    created_at: PropTypes.string,
    updated_at: PropTypes.string,
    url_path: PropTypes.string,
  }),
};

SharedDashboardView.propTypes = {
  dashboard: PropTypes.shape({
    name: PropTypes.string,
    description: PropTypes.string,
    widget_count: PropTypes.number,
    widgets: PropTypes.arrayOf(dashboardWidgetShape),
  }),
};

DashboardWidgetPreview.propTypes = {
  widget: dashboardWidgetShape,
};

WidgetStat.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
};
