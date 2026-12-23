import { Box, Button, Stack, Typography } from "@mui/material";

import type { PlaybackClock } from "../../../playbackClock";
import PlaybackTime from "../../../PlaybackTime";
import {
  CALL_PLAYER_COPY,
  LISTEN_LIVE_STATUS,
  LIVE_TURN_ROLE,
} from "../callPlayer.constants";
import { formatCallTime } from "../callTimeline";
import type { CallTimelineData } from "./callPlayer.types";
import { hasInlineLabeledLanes } from "./laneLabels";
import ListenLiveControls from "./ListenLiveControls";
import useCallColors from "./useCallColors";
import useListenLive, { type ListenLiveOptions } from "./useListenLive";

interface CallPlayerToolbarProps extends ListenLiveOptions {
  timeline: CallTimelineData;
  playhead: PlaybackClock;
  onNextFlag: () => void;
}

export default function CallPlayerToolbar({
  run,
  trial,
  trialKey,
  evidence,
  isCallLive,
  serverNow,
  timeline,
  playhead,
  onNextFlag,
}: CallPlayerToolbarProps) {
  const { laneColors } = useCallColors();
  const listen = useListenLive({
    run,
    trial,
    trialKey,
    evidence,
    isCallLive,
    serverNow,
  });

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      flexWrap="wrap"
      useFlexGap
      sx={{ px: 2.5, pt: 1.5 }}
    >
      {isCallLive && <ListenLiveControls listen={listen} />}

      <Typography
        data-testid="call-player-time"
        sx={{
          typography: "s3",
          fontVariantNumeric: "tabular-nums",
          color: "text.secondary",
        }}
      >
        {isCallLive ? (
          `${formatCallTime(timeline.total)} · ${CALL_PLAYER_COPY.liveStatusSuffix}`
        ) : (
          <>
            <PlaybackTime clock={playhead} />
            {` / ${formatCallTime(timeline.total)}`}
          </>
        )}
      </Typography>

      {listen.listenStatus === LISTEN_LIVE_STATUS.ERROR && isCallLive && (
        <Typography sx={{ typography: "s3", color: "status.warning.fg" }}>
          {CALL_PLAYER_COPY.listenLiveStreamError}
        </Typography>
      )}

      {timeline.errorFlagCount > 0 && (
        <Typography
          component="span"
          data-testid="call-flag-count"
          sx={{
            typography: "s3",
            fontWeight: 600,
            color: "status.danger.fg",
            bgcolor: "status.danger.bg",
            px: 1,
            py: 0.25,
            borderRadius: 10,
          }}
        >
          {CALL_PLAYER_COPY.flagCountLabel(timeline.errorFlagCount)}
        </Typography>
      )}

      {!hasInlineLabeledLanes(timeline.lanes) &&
        timeline.lanes
          .filter((lane) => lane.role !== LIVE_TURN_ROLE.WORKER)
          .map((lane) => (
            <Stack
              key={lane.id}
              direction="row"
              alignItems="center"
              spacing={0.5}
              sx={{ minWidth: 0 }}
            >
              <Box
                sx={{
                  width: 8,
                  height: 8,
                  borderRadius: "50%",
                  bgcolor: laneColors[lane.role],
                  flexShrink: 0,
                }}
              />
              <Typography
                noWrap
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  maxWidth: 160,
                }}
              >
                {lane.label}
              </Typography>
            </Stack>
          ))}

      <Box sx={{ flex: 1 }} />

      {timeline.navigableFlags.length > 0 && (
        <Button
          data-testid="call-next-flag-button"
          size="small"
          color="inherit"
          variant="outlined"
          onClick={onNextFlag}
        >
          {CALL_PLAYER_COPY.nextFlagLabel}
        </Button>
      )}
    </Stack>
  );
}
