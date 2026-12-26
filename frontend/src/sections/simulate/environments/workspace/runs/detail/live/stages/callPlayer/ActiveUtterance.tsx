import { useSyncExternalStore } from "react";
import { Box, Typography } from "@mui/material";

import type { PlaybackClock } from "../../../playbackClock";
import { CALL_PLAYER_COPY, LIVE_TURN_ROLE } from "../callPlayer.constants";
import { findActiveTurnAtTime } from "../callTimeline";
import type { CallTimelineData, CallTurn } from "./callPlayer.types";
import { speakerDisplayName } from "./laneLabels";

interface ActiveUtteranceProps {
  timeline: CallTimelineData;
  playhead: PlaybackClock;
  isCallLive: boolean;
  focusedTurnId: string | null;
  showTranscript: boolean;
  isLoadingEvidence: boolean;
  isEvidenceError: boolean;
}

export default function ActiveUtterance({
  timeline,
  playhead,
  isCallLive,
  focusedTurnId,
  showTranscript,
  isLoadingEvidence,
  isEvidenceError,
}: ActiveUtteranceProps) {
  // The turn itself, not the time: this line renders again only when it changes.
  const turnAtHead = useSyncExternalStore<CallTurn | null>(
    playhead.subscribe,
    () =>
      findActiveTurnAtTime(
        timeline.turns,
        isCallLive ? timeline.total : playhead.get(),
      ),
  );
  const activeTurn =
    (focusedTurnId &&
      timeline.turns.find((turn) => turn.id === focusedTurnId)) ||
    turnAtHead;

  return (
    <Typography
      data-testid="call-active-utterance"
      sx={{ typography: "s1", flex: 1, minWidth: 0 }}
      noWrap={!showTranscript}
    >
      {isLoadingEvidence && timeline.turns.length === 0 ? (
        <Box component="span" sx={{ color: "text.tertiary" }}>
          {CALL_PLAYER_COPY.loadingEvidence}
        </Box>
      ) : isEvidenceError && timeline.turns.length === 0 ? (
        <Box component="span" sx={{ color: "status.danger.fg" }}>
          {CALL_PLAYER_COPY.evidenceErrorTitle}
        </Box>
      ) : activeTurn ? (
        <>
          <Box
            component="span"
            sx={{
              fontWeight: 600,
              color:
                activeTurn.role === LIVE_TURN_ROLE.AGENT ||
                activeTurn.role === LIVE_TURN_ROLE.WORKER
                  ? "status.discovery.fg"
                  : "text.secondary",
              mr: 1,
            }}
          >
            {speakerDisplayName(activeTurn, timeline.lanes)}
          </Box>
          {activeTurn.text}
        </>
      ) : (
        <Box component="span" sx={{ color: "text.tertiary" }}>
          {isCallLive
            ? CALL_PLAYER_COPY.waitingForCall
            : CALL_PLAYER_COPY.recordingUnavailable}
        </Box>
      )}
    </Typography>
  );
}
