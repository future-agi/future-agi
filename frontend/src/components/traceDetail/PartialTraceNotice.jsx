import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";

function hasSpan(entries, spanId) {
  const pending = [...(entries ?? [])];
  while (pending.length) {
    const entry = pending.pop();
    if (entry?.observation_span?.id === spanId) return true;
    pending.push(...(entry?.children ?? []));
  }
  return false;
}

/**
 * Says that a trace opened with only its first spans, how many more it has and
 * where they are. Renders nothing for a trace that is here in full.
 */
export default function PartialTraceNotice({
  trace,
  traceId,
  spanId,
  spanListAvailable = true,
}) {
  const truncated = Boolean(trace?.spans_truncated);
  const spans = trace?.observation_spans;
  const spanLeftOut = useMemo(
    () => truncated && Boolean(spanId) && !hasSpan(spans, spanId),
    [truncated, spans, spanId],
  );
  if (!truncated) return null;
  const total = trace.trace_span_count;
  const shown = trace.summary?.total_spans;
  const counted = Number.isFinite(total) && Number.isFinite(shown);
  const left = counted ? total - shown : null;
  const them = left === 1 ? "it" : "them";
  return (
    <Box
      role="note"
      aria-label="Spans not shown"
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
        {counted
          ? `Showing the first ${shown.toLocaleString("en-US")} of ${total.toLocaleString("en-US")} spans`
          : "Showing only the first spans of this trace"}
      </Typography>
      <Typography
        variant="caption"
        component="div"
        color="text.secondary"
        sx={{ overflowWrap: "anywhere" }}
      >
        {counted
          ? `${left.toLocaleString("en-US")} more ${left === 1 ? "is" : "are"} not shown, and the totals here leave ${them} out.`
          : "More are not shown, and the totals here leave them out."}
        {spanListAvailable &&
          ` To see ${them}, filter the span list by trace ID ${traceId ?? trace.trace?.id}.`}
        {spanLeftOut && " The span you opened is not among those shown."}
      </Typography>
    </Box>
  );
}

PartialTraceNotice.propTypes = {
  trace: PropTypes.shape({
    trace: PropTypes.object,
    observation_spans: PropTypes.array,
    summary: PropTypes.object,
    spans_truncated: PropTypes.bool,
    trace_span_count: PropTypes.number,
  }),
  traceId: PropTypes.string,
  /** The span the trace was opened at, if any. */
  spanId: PropTypes.string,
  /** False for a viewer of a shared link, who has no span list. */
  spanListAvailable: PropTypes.bool,
};
