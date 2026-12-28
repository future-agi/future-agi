import type { MutableRefObject, ReactNode, Ref } from "react";
import { Box, Stack, Typography } from "@mui/material";

import { CALL_PLAYER_COPY } from "../callPlayer.constants";
import type { CallTimelineData } from "./callPlayer.types";
import { speakerDisplayName } from "./laneLabels";
import TranscriptBubble from "./TranscriptBubble";

interface CallTranscriptProps {
  timeline: CallTimelineData;
  focusedTurnId: string | null;
  turnElementRefs: MutableRefObject<Map<string, HTMLDivElement>>;
  transcriptEndRef: Ref<HTMLDivElement>;
  footer: ReactNode;
}

export default function CallTranscript({
  timeline,
  focusedTurnId,
  turnElementRefs,
  transcriptEndRef,
  footer,
}: CallTranscriptProps) {
  return (
    <Box data-testid="call-transcript-panel" sx={{ p: 2.5 }}>
      {timeline.turns.length === 0 ? (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {CALL_PLAYER_COPY.transcriptEmpty}
        </Typography>
      ) : (
        <Stack spacing={1.5}>
          {timeline.turns.map((turn) => (
            <TranscriptBubble
              key={turn.id}
              turn={turn}
              speakerName={speakerDisplayName(turn, timeline.lanes)}
              highlighted={focusedTurnId === turn.id}
              bubbleRef={(node) => {
                if (node) {
                  turnElementRefs.current.set(turn.id, node);
                } else {
                  turnElementRefs.current.delete(turn.id);
                }
              }}
            />
          ))}
          <Box ref={transcriptEndRef} />
        </Stack>
      )}
      {footer}
    </Box>
  );
}
