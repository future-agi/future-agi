import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { useVoiceCallDetail } from "src/sections/agents/helper";
import VoiceLeftPanel from "src/components/VoiceDetailDrawerV2/VoiceLeftPanel";
import ContentSkeleton from "src/components/content-skeleton";
import { buildCallActivity, withTurnIds } from "./callActivity";

// A one-line centred note in place of the panel.
const PanelNote = ({ children, color = "text.disabled" }) => (
  <Typography
    typography="caption"
    color={color}
    sx={{ py: 2, textAlign: "center", display: "block" }}
  >
    {children}
  </Typography>
);

PanelNote.propTypes = { children: PropTypes.node, color: PropTypes.string };

/**
 * The Conversation view of the trace drawer, for a call whose recording was
 * captured as an attachment: the Voice Observability left panel, with the
 * recording on top and the transcript below. It reads the same call detail
 * Voice Observability reads, and adds the call's tool spans from the
 * drawer's tree as background activity; choosing one opens that span in the
 * detail pane on the right.
 */
export default function TraceCallPanel({
  traceId,
  projectId,
  spans,
  onSelectSpan,
}) {
  const { data, isFetching, error } = useVoiceCallDetail(traceId, {
    enabled: !!traceId,
    projectId,
  });

  // The root span the call detail picked; activity is read only below it.
  const rootSpanId = data?.observation_span?.[0]?.id ?? null;

  // Turn ids depend on the call detail alone, so a refreshed tree never
  // gives the transcript a new identity (that would reset its scroll).
  const transcript = useMemo(
    () => withTurnIds(data?.transcript),
    [data?.transcript],
  );

  const activity = useMemo(
    () => buildCallActivity({ tree: spans, rootSpanId, transcript }).activity,
    [spans, rootSpanId, transcript],
  );

  const call = useMemo(() => {
    if (!data) return data;
    return {
      // This call was found by its attachment recording, so the panel must
      // never fall back to legacy recording URLs when the projection is
      // missing: default it to null, and let the detail's own value win.
      recording_attachment: null,
      ...data,
      id: data.id || traceId,
      trace_id: data.trace_id || traceId,
      project_id: projectId,
      module: "project",
      ...(Array.isArray(data.transcript) && { transcript }),
    };
  }, [data, traceId, projectId, transcript]);

  if (error) {
    return <PanelNote color="error.main">Failed to load call</PanelNote>;
  }
  if (isFetching && !call) return <ContentSkeleton variant="panel" />;
  if (!call) {
    return <PanelNote>No call data available for this trace</PanelNote>;
  }

  return (
    <Box
      sx={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}
    >
      {/* The trace variant: round play button, peaks waveform, and a seek
          bar when there are no peaks. */}
      <VoiceLeftPanel
        data={call}
        recordingVariant="trace"
        activity={activity}
        onSelectActivity={onSelectSpan}
      />
    </Box>
  );
}

TraceCallPanel.propTypes = {
  traceId: PropTypes.string,
  projectId: PropTypes.string,
  // The drawer's span tree before any filter, and its span selection that
  // opens a span without toggling it closed.
  spans: PropTypes.array,
  onSelectSpan: PropTypes.func,
};
