import PropTypes from "prop-types";
import { useMemo } from "react";
import { Box, Stack, Typography } from "@mui/material";

import {
  callTranscript,
  useCallExecutionV3Detail,
} from "src/api/simulate-environments/runDetail";
import CallAnalyticsView from "src/components/VoiceDetailDrawerV2/CallAnalyticsView";
import VoiceLeftPanel from "src/components/VoiceDetailDrawerV2/VoiceLeftPanel";
import { simulateAnalyticsProps } from "src/components/VoiceDetailDrawerV2/formatters";
import { VoiceAudioScope } from "src/components/VoiceDetailDrawerV2/voiceAudioStore";
import { runOutcome } from "../detail/trace/traceTable.constants";
import CompareColumnSkeleton from "./CompareColumnSkeleton";

const chipSx = {
  display: "inline-flex",
  alignItems: "center",
  gap: 0.5,
  px: 1,
  py: 0.25,
  border: "1px solid",
  borderColor: "divider",
  borderRadius: 0.75,
  typography: "s2",
  color: "text.secondary",
};

// "Label : value", the design's call chips.
function Chip({ label, value, tone }) {
  return (
    <Box component="span" sx={chipSx}>
      {`${label} :`}
      <Box
        component="span"
        sx={{ color: tone ?? "text.primary", fontWeight: "fontWeightMedium" }}
      >
        {value}
      </Box>
    </Box>
  );
}
Chip.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.node.isRequired,
  tone: PropTypes.string,
};

const capitalize = (text) =>
  text
    ? `${text.charAt(0).toUpperCase()}${text.slice(1).replace(/_/g, " ")}`
    : text;

/**
 * One run's call in the compare drawer, laid out as the design has it: its
 * chips, its figures, latency, cost and summary, then (voice) its recording
 * with a player of its own and its transcript, or (chat) the transcript given.
 */
export default function CompareVoiceColumn({ callId, transcript = null }) {
  const { data, isPending, isError } = useCallExecutionV3Detail(
    callId,
    !!callId,
  );
  const call = useMemo(
    () =>
      data
        ? {
            ...data,
            transcript: callTranscript(data),
            module: "simulate",
            origin: "simulate",
          }
        : null,
    [data],
  );
  // A chat call's strip has no interruption split or speaking rates.
  if (isPending) return <CompareColumnSkeleton figures={transcript ? 9 : 12} />;
  if (isError || !call)
    return (
      <Typography sx={{ typography: "s2", color: "text.disabled", p: 2 }}>
        Couldn&apos;t load this call.
      </Typography>
    );
  const provider = call.provider || call.call_metadata?.provider;
  const phone = call.phone_number;
  // As the panel reads it: a recording alone needs no transcript's height.
  const spoken = call.transcript.some((turn) => turn.speaker_role !== "system");
  // The call can complete while its trial errors: the outcome says which.
  const outcome = call.outcome ? runOutcome(call.outcome) : null;
  return (
    <Stack spacing={2} sx={{ p: 2 }}>
      <Stack direction="row" flexWrap="wrap" gap={0.75}>
        {call.call_type && <Chip label="Type" value={call.call_type} />}
        {call.status && (
          <Chip
            label="Status"
            value={capitalize(call.status)}
            tone={call.status === "completed" ? "status.success.fg" : undefined}
          />
        )}
        {outcome && (
          <Chip
            label="Outcome"
            value={outcome.label}
            tone={outcome.role ? outcome.color : undefined}
          />
        )}
        {phone && <Chip label="Phone" value={phone} />}
        {provider && <Chip label="Provider" value={provider} />}
      </Stack>
      <CallAnalyticsView
        {...simulateAnalyticsProps(call)}
        kpiColumns={4}
        hideEmpty
      />
      {transcript ?? (
        <VoiceAudioScope>
          <Box
            sx={{
              display: "flex",
              "& > *": { flex: 1, minWidth: 0 },
              ...(spoken && { minHeight: 480 }),
            }}
          >
            <VoiceLeftPanel data={call} embedded hidePathTabs />
          </Box>
          {!spoken && (
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              No transcript was recorded for this call.
            </Typography>
          )}
        </VoiceAudioScope>
      )}
    </Stack>
  );
}
CompareVoiceColumn.propTypes = {
  callId: PropTypes.string.isRequired,
  // A chat call's transcript, in place of the voice recording and transcript.
  transcript: PropTypes.node,
};
