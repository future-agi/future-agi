import { useId } from "react";
import type { ComponentType, ReactElement } from "react";
import { Box, ButtonBase, Typography } from "@mui/material";
import type { Theme } from "@mui/material/styles";

import CustomTooltipJs from "src/components/tooltip";
import { formatMs, formatStartTimeByRequiredFormat } from "src/utils/utils";

import type {
  SessionTimeline as SessionTimelineModel,
  TimelineBar,
} from "./sessionModel";

export interface SessionTimelineProps {
  // buildTimeline(traces): { bars, lanes, omitted }.
  timeline: SessionTimelineModel;
  selectedTraceId: string | null;
  onSelectTrace: (traceId: string) => void;
}

// The JS tooltip, typed here for what this rail passes it.
const CustomTooltip = CustomTooltipJs as unknown as ComponentType<{
  show: boolean;
  title: string;
  placement?: "top";
  children: ReactElement;
}>;

// The DS border roles the MUI palette type does not declare. Optional, so a
// theme without them (a bare test theme) falls back instead of throwing.
type DsPalette = Theme["palette"] & { border?: { focus?: string } };

const focusRing = (t: Theme) =>
  `2px solid ${(t.palette as DsPalette).border?.focus ?? t.palette.primary.main}`;

// Vertical rhythm of the rail, in theme spacing units: each lane is a bar plus
// the gap below it.
const BAR_HEIGHT = 1;
const LANE_PITCH = 1.5;
const MAX_RAIL_HEIGHT = 7;

// What a bar says, to screen readers and in its tooltip. It names the trace by
// its position, never by its ID, so the ID appears only in the trace's header.
function barLabel(bar: TimelineBar): string {
  const time =
    formatStartTimeByRequiredFormat(bar.startedAt, "HH:mm:ss") ?? bar.startedAt;
  return `Trace ${bar.traceIndex + 1}, ${time}, ${formatMs(bar.latencyMs)}`;
}

// The session's traces on one time axis: a bar per trace, placed by its start
// and sized by its latency, with overlapping traces packed into lanes.
// Clicking a bar selects that trace.
export default function SessionTimeline({
  timeline,
  selectedTraceId,
  onSelectTrace,
}: SessionTimelineProps) {
  // Called before the early return so the hook order never changes.
  const headingId = useId();
  const { bars, lanes, omitted } = timeline;
  if (bars.length === 0 && omitted === 0) return null;

  return (
    <Box
      data-testid="session-timeline"
      sx={{ display: "flex", flexDirection: "column", gap: 0.5, minWidth: 0 }}
    >
      <Typography
        id={headingId}
        sx={{ typography: "s3", color: "text.secondary" }}
      >
        Timeline
      </Typography>
      {bars.length > 0 && (
        // The padding keeps a focused bar's outline inside the scroll box.
        <Box
          sx={{
            p: 0.25,
            maxHeight: (t: Theme) => t.spacing(MAX_RAIL_HEIGHT),
            overflowX: "hidden",
            overflowY: "auto",
          }}
        >
          <Box
            role="group"
            aria-labelledby={headingId}
            sx={{
              position: "relative",
              height: (t: Theme) =>
                t.spacing(lanes * LANE_PITCH - (LANE_PITCH - BAR_HEIGHT)),
            }}
          >
            {bars.map((bar) => {
              const label = barLabel(bar);
              const selected = bar.traceId === selectedTraceId;
              return (
                <CustomTooltip
                  key={`${bar.traceIndex}:${bar.traceId}`}
                  show
                  title={label}
                  placement="top"
                >
                  <ButtonBase
                    data-testid="session-timeline-bar"
                    data-trace-id={bar.traceId}
                    data-trace-index={bar.traceIndex}
                    data-lane={bar.lane}
                    aria-label={label}
                    aria-pressed={selected}
                    onClick={() => onSelectTrace(bar.traceId)}
                    sx={{
                      position: "absolute",
                      left: `${bar.leftPct}%`,
                      width: `${bar.widthPct}%`,
                      top: (t: Theme) => t.spacing(bar.lane * LANE_PITCH),
                      height: (t: Theme) => t.spacing(BAR_HEIGHT),
                      minWidth: 0,
                      borderRadius: "4px",
                      bgcolor: "border.strong",
                      transition: (t: Theme) =>
                        t.transitions.create("background-color", {
                          duration: t.transitions.duration.shortest,
                        }),
                      "&:hover": { bgcolor: "text.tertiary" },
                      '&[aria-pressed="true"], &[aria-pressed="true"]:hover': {
                        bgcolor: "text.primary",
                      },
                      "&.Mui-focusVisible, &:focus-visible": {
                        outline: focusRing,
                        outlineOffset: 0,
                      },
                    }}
                  />
                </CustomTooltip>
              );
            })}
          </Box>
        </Box>
      )}
      {omitted > 0 && (
        <Typography
          data-testid="session-timeline-omitted"
          sx={{ typography: "s3", color: "text.secondary" }}
        >
          {omitted === 1
            ? "1 trace has no start time and isn't on the timeline"
            : `${omitted} traces have no start time and aren't on the timeline`}
        </Typography>
      )}
    </Box>
  );
}
