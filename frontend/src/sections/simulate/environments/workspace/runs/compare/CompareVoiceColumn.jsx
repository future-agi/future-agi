import PropTypes from "prop-types";
import { useMemo } from "react";
import { Box, Stack, Typography } from "@mui/material";

import ContentSkeleton from "src/components/content-skeleton";
import {
  callTranscript,
  useCallExecutionV3Detail,
} from "src/api/simulate-environments/runDetail";
import CallAnalyticsView from "src/components/VoiceDetailDrawerV2/CallAnalyticsView";
import CallDetailsBar from "src/components/VoiceDetailDrawerV2/CallDetailsBar";
import TranscriptView from "src/components/VoiceDetailDrawerV2/TranscriptView";
import { simulateAnalyticsProps } from "src/components/VoiceDetailDrawerV2/formatters";

/**
 * One run's voice call in the compare drawer, read with the voice drawer's
 * own panels: its details, its analytics, then its transcript.
 */
export default function CompareVoiceColumn({ callId }) {
  const { data, isPending, isError } = useCallExecutionV3Detail(
    callId,
    !!callId,
  );
  const call = useMemo(
    () => (data ? { ...data, transcript: callTranscript(data) } : null),
    [data],
  );
  if (isPending)
    return (
      <Box sx={{ p: 2 }}>
        <ContentSkeleton />
      </Box>
    );
  if (isError || !call)
    return (
      <Typography sx={{ typography: "s2", color: "text.disabled", p: 2 }}>
        Couldn&apos;t load this call.
      </Typography>
    );
  return (
    <Stack spacing={1.5} sx={{ pb: 2 }}>
      <CallDetailsBar data={call} />
      <Box sx={{ px: 1.5 }}>
        <CallAnalyticsView {...simulateAnalyticsProps(call)} />
      </Box>
      {call.transcript?.length > 0 && (
        <Box sx={{ px: 1.5 }}>
          <TranscriptView
            transcript={call.transcript}
            customerName={call.persona}
            participants={call.participants}
            hasCustomer={call.has_customer}
            embedded
          />
        </Box>
      )}
    </Stack>
  );
}
CompareVoiceColumn.propTypes = { callId: PropTypes.string.isRequired };
