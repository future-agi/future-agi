import { useMemo, type MouseEvent } from "react";
import { Box, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";

import type { PlaybackClock } from "../../../playbackClock";
import {
  CALL_PLAYER_COPY,
  CALL_TIMELINE_LAYOUT,
  LIVE_TURN_ROLE,
} from "../callPlayer.constants";
import CallPlayheadLine from "../CallPlayheadLine";
import type { CallMarker, CallTimelineData } from "./callPlayer.types";
import { hasInlineLabeledLanes } from "./laneLabels";
import TimelineLanes from "./TimelineLanes";
import TimelineMarkers from "./TimelineMarkers";
import useCallColors from "./useCallColors";

interface CallTimelineProps {
  timeline: CallTimelineData;
  playhead: PlaybackClock;
  isCallLive: boolean;
  activeMarkerId: string | null;
  onTimelineClick: (event: MouseEvent<SVGSVGElement>) => void;
  onSelectMarker: (marker: CallMarker) => void;
}

export default function CallTimeline({
  timeline,
  playhead,
  isCallLive,
  activeMarkerId,
  onTimelineClick,
  onSelectMarker,
}: CallTimelineProps) {
  const theme = useTheme();
  const { laneColors } = useCallColors();
  const showLaneLabels = hasInlineLabeledLanes(timeline.lanes);

  const spanSeconds = isCallLive
    ? Math.max(timeline.total, CALL_TIMELINE_LAYOUT.LIVE_MIN_SPAN_SECONDS)
    : Math.max(timeline.total, CALL_TIMELINE_LAYOUT.MIN_FINISHED_SPAN_SECONDS);

  const toX = (seconds: number) =>
    (Math.max(0, seconds) / spanSeconds) * CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH;

  const laneRows = useMemo(() => {
    let cursorY = CALL_TIMELINE_LAYOUT.TOP_PADDING;
    return timeline.lanes.map((lane) => {
      const row = {
        ...lane,
        y: cursorY,
        cy: cursorY + lane.height / 2,
      };
      cursorY += lane.height + CALL_TIMELINE_LAYOUT.LANE_GAP;
      return row;
    });
  }, [timeline.lanes]);

  const svgHeight =
    laneRows.length > 0
      ? laneRows[laneRows.length - 1].y +
        laneRows[laneRows.length - 1].height +
        CALL_TIMELINE_LAYOUT.LANE_GAP
      : CALL_TIMELINE_LAYOUT.TOP_PADDING +
        CALL_TIMELINE_LAYOUT.MAIN_LANE_HEIGHT * 2 +
        CALL_TIMELINE_LAYOUT.LANE_GAP * 2;

  return (
    <Box
      sx={{
        px: 2.5,
        pt: 0.75,
        ...(showLaneLabels
          ? { display: "flex", alignItems: "stretch", gap: 1 }
          : {}),
      }}
    >
      {showLaneLabels && (
        <Box
          data-testid="call-timeline-lane-labels"
          sx={{ position: "relative", width: 120, flexShrink: 0 }}
        >
          {laneRows.map((lane) => (
            <Box
              key={lane.id}
              data-testid="call-lane-label"
              data-lane-label-role={lane.role}
              sx={{
                position: "absolute",
                left: 0,
                right: 0,
                top: `${(lane.y / svgHeight) * 100}%`,
                height: `${(lane.height / svgHeight) * 100}%`,
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                pr: 0.5,
              }}
            >
              <Box
                sx={{
                  width: 6,
                  height: 6,
                  borderRadius: "50%",
                  bgcolor: laneColors[lane.role],
                  flexShrink: 0,
                }}
              />
              <Typography
                noWrap
                title={lane.label}
                sx={{
                  typography: "s3",
                  fontWeight: lane.role === LIVE_TURN_ROLE.WORKER ? 600 : 500,
                  color: "text.secondary",
                  minWidth: 0,
                }}
              >
                {lane.label}
              </Typography>
            </Box>
          ))}
        </Box>
      )}
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <svg
          data-testid="call-timeline-svg"
          viewBox={`0 0 ${CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH} ${svgHeight}`}
          style={{
            width: "100%",
            height: "auto",
            display: "block",
            cursor: isCallLive ? "default" : "pointer",
          }}
          role="img"
          aria-label={CALL_PLAYER_COPY.svgAriaLabel}
          onClick={onTimelineClick}
        >
          <TimelineLanes laneRows={laneRows} turns={timeline.turns} toX={toX} />
          <TimelineMarkers
            markers={timeline.markers}
            laneRows={laneRows}
            svgHeight={svgHeight}
            activeMarkerId={activeMarkerId}
            onSelectMarker={onSelectMarker}
            toX={toX}
          />
          <CallPlayheadLine
            clock={playhead}
            liveSeconds={isCallLive ? timeline.total : null}
            toX={toX}
            y1={CALL_TIMELINE_LAYOUT.TOP_PADDING - 6}
            y2={svgHeight - 2}
            stroke={theme.palette.text.primary}
            strokeWidth="2"
          />
        </svg>
      </Box>
    </Box>
  );
}
