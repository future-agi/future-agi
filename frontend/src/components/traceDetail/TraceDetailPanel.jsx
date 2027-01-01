import React, { useState, useCallback, useMemo } from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import SideDrawer from "src/components/side-drawer";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import CopyButton from "src/sections/common/ux/CopyButton";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import {
  formatLatency,
  formatCost,
  formatTokenCount,
} from "src/sections/projects/LLMTracing/formatters";
import SpanTreeTimeline from "./SpanTreeTimeline";
import SpanDetailPane from "./SpanDetailPane";
import PartialTraceNotice from "./PartialTraceNotice";
import ContentSkeleton from "src/components/content-skeleton";
import { getSummaryRootSpanId } from "./traceUsageTotals";

const PANEL_WIDTH = "60vw";

// Shared by trace and session drawers. Keep scope separate from monetary price
// availability: even a known zero says nothing about missing source requests.
export function CaptureCoverageNotice({ coverage }) {
  if (!coverage?.coverage_unknown) return null;
  const count = coverage.request_count;
  return (
    <Box
      role="note"
      aria-label="Capture coverage"
      sx={{
        px: 2,
        py: 1,
        borderBottom: 1,
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <Typography
        variant="caption"
        component="div"
        color="text.primary"
        sx={{ fontWeight: 500 }}
      >
        {count
          ? `Usage counts only the ${count.toLocaleString()} model call${count === 1 ? "" : "s"} we received`
          : "We haven't received any model calls"}
      </Typography>
      <Typography variant="caption" component="div" color="text.secondary">
        Some calls may not have been sent, and the agent&apos;s own run summary
        isn&apos;t added, so the real total may be higher.
      </Typography>
    </Box>
  );
}

CaptureCoverageNotice.propTypes = {
  coverage: PropTypes.shape({
    scope: PropTypes.oneOf(["observed_requests"]).isRequired,
    source_summary_present: PropTypes.bool.isRequired,
    request_count: PropTypes.number.isRequired,
    coverage_unknown: PropTypes.bool.isRequired,
  }),
};

const TraceDetailPanel = ({ traceId, open, onClose, projectId }) => {
  const [selectedSpanId, setSelectedSpanId] = useState(null);

  const { data, isLoading } = useGetTraceDetail(open ? traceId : null, {
    projectId,
    acceptPartial: true,
  });

  const spans = data?.observation_spans;
  const summary = data?.summary;
  const rootSpanId = useMemo(() => getSummaryRootSpanId(spans), [spans]);

  // Find selected span data from the tree
  const selectedSpanData = useMemo(() => {
    if (!selectedSpanId || !spans) return null;
    function find(entries) {
      for (const entry of entries) {
        const span = entry.observation_span;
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

  const handleSelectSpan = useCallback((spanId) => {
    setSelectedSpanId((prev) => (prev === spanId ? null : spanId));
  }, []);

  return (
    <SideDrawer
      size="lg"
      open={open}
      onClose={onClose}
      variant="persistent"
      PaperProps={{
        sx: {
          width: PANEL_WIDTH,
          height: "100vh",
          position: "fixed",
          borderRadius: 0,
          display: "flex",
          flexDirection: "column",
          borderLeft: "1px solid",
          borderColor: "divider",
        },
      }}
      ModalProps={{
        BackdropProps: { style: { backgroundColor: "transparent" } },
      }}
    >
      {/* Header */}
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{
          px: 2,
          py: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ minWidth: 0 }}
        >
          <Typography
            variant="body2"
            sx={{ fontSize: 11, color: "text.secondary", whiteSpace: "nowrap" }}
          >
            Trace ID :
          </Typography>
          <CustomTooltip
            show={Boolean(traceId)}
            title={traceId || ""}
            placement="bottom"
            size="small"
            arrow
          >
            <Typography
              variant="body2"
              noWrap
              sx={{
                fontSize: 11,
                fontWeight: 500,
                fontFamily: "monospace",
                minWidth: 0,
                maxWidth: 180,
                overflow: "hidden",
                textOverflow: "ellipsis",
              }}
            >
              {traceId}
            </Typography>
          </CustomTooltip>
          {traceId && (
            <CopyButton
              value={traceId}
              tooltip="Copy Trace ID"
              toast="Trace ID copied"
              iconSize={14}
              sx={{ flexShrink: 0 }}
            />
          )}
        </Stack>

        <Stack direction="row" spacing={0.5}>
          <IconButton size="small">
            <Iconify icon="solar:printer-linear" width={18} />
          </IconButton>
          <IconButton size="small">
            <Iconify icon="solar:download-minimalistic-linear" width={18} />
          </IconButton>
          <IconButton size="small">
            <Iconify icon="solar:share-linear" width={18} />
          </IconButton>
          <IconButton size="small">
            <Iconify icon="solar:full-screen-linear" width={18} />
          </IconButton>
          <IconButton size="small" onClick={onClose}>
            <Iconify icon="solar:close-linear" width={18} />
          </IconButton>
        </Stack>
      </Stack>

      {/* Tab bar + summary */}
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{
          px: 2,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Stack direction="row" alignItems="center" spacing={1}>
          <Iconify icon="solar:link-linear" width={14} color="primary.main" />
          <Typography
            variant="body2"
            sx={{ fontSize: 11, fontWeight: 600, color: "primary.main" }}
          >
            Trace
          </Typography>
        </Stack>

        {summary && (
          <Stack direction="row" spacing={2}>
            <Typography variant="caption" color="text.secondary">
              {summary.totalSpans || summary.total_spans}{" "}
              {(summary.totalSpans || summary.total_spans) === 1
                ? "span"
                : "spans"}
            </Typography>
            <Typography variant="caption" color="text.secondary">
              {formatLatency(summary.total_duration_ms)}
            </Typography>
            <Typography variant="caption" color="text.secondary">
              {formatTokenCount(summary.total_tokens)}{" "}
              {data?.capture_coverage ? "observed tokens" : "tokens"}
            </Typography>
            <Typography variant="caption" color="text.secondary">
              {data?.capture_coverage && "Observed cost: "}
              {formatCost(summary.total_cost)}
            </Typography>
          </Stack>
        )}
      </Stack>

      <PartialTraceNotice trace={data} traceId={traceId} />
      <CaptureCoverageNotice coverage={data?.capture_coverage} />

      {/* Search bar */}
      <Box
        sx={{
          px: 2,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            px: 1.5,
            py: 0.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <Iconify
            icon="solar:magnifier-linear"
            width={14}
            color="text.disabled"
          />
          <Typography
            variant="body2"
            sx={{ fontSize: 11, color: "text.disabled" }}
          >
            Search
          </Typography>
        </Box>
      </Box>

      {/* Main content */}
      <Box sx={{ flex: 1, display: "flex", overflow: "hidden" }}>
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
        ) : (
          <>
            {/* Span Tree + Timeline */}
            <Box
              sx={{
                flex: selectedSpanData ? "0 0 50%" : 1,
                overflow: "auto",
                borderRight: selectedSpanData ? "1px solid" : "none",
                borderColor: "divider",
                transition: "flex 200ms ease",
              }}
            >
              <SpanTreeTimeline
                spans={spans}
                selectedSpanId={selectedSpanId}
                onSelectSpan={handleSelectSpan}
                traceSummary={summary}
                summaryRootSpanId={rootSpanId}
              />
            </Box>

            {/* Span Detail Pane */}
            {selectedSpanData && (
              <Box sx={{ flex: "0 0 50%", minWidth: 0, overflow: "auto" }}>
                <SpanDetailPane
                  entry={selectedSpanData}
                  isRootSpan={selectedSpanId === rootSpanId}
                  traceSummary={summary}
                  projectId={projectId}
                  onClose={() => setSelectedSpanId(null)}
                />
              </Box>
            )}
          </>
        )}
      </Box>
    </SideDrawer>
  );
};

TraceDetailPanel.propTypes = {
  traceId: PropTypes.string,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  projectId: PropTypes.string,
};

export default React.memo(TraceDetailPanel);
