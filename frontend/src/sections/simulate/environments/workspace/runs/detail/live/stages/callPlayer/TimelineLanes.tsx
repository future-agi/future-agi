import { alpha, useTheme } from "@mui/material/styles";

import { CALL_TIMELINE_LAYOUT, LIVE_TURN_ROLE } from "../callPlayer.constants";
import { buildTurnBars } from "../callTimeline";
import type { CallLaneRow, CallTurn } from "./callPlayer.types";
import useCallColors from "./useCallColors";

// Plain JS whose default makes TypeScript read the options as the literal 6.
const barsForTurn = buildTurnBars as unknown as (
  turn: CallTurn,
  options: { turnWidth: number },
) => number[];

interface TimelineLanesProps {
  laneRows: CallLaneRow[];
  turns: CallTurn[];
  toX: (seconds: number) => number;
}

export default function TimelineLanes({
  laneRows,
  turns,
  toX,
}: TimelineLanesProps) {
  const theme = useTheme();
  const { agentColor, infoColor, dangerColor, laneColors } = useCallColors();
  const laneBackdropAlpha = theme.palette.mode === "dark" ? 0.12 : 0.05;

  return (
    <>
      {laneRows.map((lane) =>
        lane.role === LIVE_TURN_ROLE.WORKER ? (
          <g
            key={lane.id}
            data-lane-role={lane.role}
            data-lane-name={lane.label}
          >
            <rect
              x="0"
              y={lane.y}
              width={CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH}
              height={lane.height}
              rx="4"
              fill={alpha(theme.palette.text.secondary, laneBackdropAlpha)}
            />
            {lane.worker.start != null && lane.worker.end != null && (
              <rect
                x={toX(lane.worker.start)}
                y={lane.cy - CALL_TIMELINE_LAYOUT.WORKER_BAR_HEIGHT / 2}
                width={Math.max(
                  4,
                  toX(lane.worker.end) - toX(lane.worker.start),
                )}
                height={CALL_TIMELINE_LAYOUT.WORKER_BAR_HEIGHT}
                rx="4"
                fill={alpha(
                  lane.worker.hasError ? dangerColor : agentColor,
                  lane.worker.hasError ? 0.24 : 0.3,
                )}
              />
            )}
            {lane.worker.ticks.map((tick) => (
              <circle
                key={tick.id}
                cx={toX(tick.at)}
                cy={lane.cy}
                r="3.5"
                fill={tick.isError ? dangerColor : agentColor}
              >
                <title>{tick.label}</title>
              </circle>
            ))}
            <title>{lane.label}</title>
          </g>
        ) : (
          <g key={lane.id} data-lane-role={lane.role}>
            <rect
              x="0"
              y={lane.y}
              width={CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH}
              height={lane.height}
              rx="4"
              fill={alpha(
                lane.role === LIVE_TURN_ROLE.AGENT
                  ? agentColor
                  : lane.role === LIVE_TURN_ROLE.SYSTEM
                    ? infoColor
                    : theme.palette.text.secondary,
                laneBackdropAlpha,
              )}
            />
            {turns
              .filter((turn) => turn.laneId === lane.id)
              .map((turn) => {
                const startX = toX(turn.start);
                const endX = Math.min(
                  CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH,
                  toX(turn.displayEnd),
                );
                const turnWidth = Math.max(
                  CALL_TIMELINE_LAYOUT.MIN_TURN_WIDTH,
                  endX - startX,
                );
                const clampedStartX = Math.max(
                  0,
                  Math.min(
                    startX,
                    CALL_TIMELINE_LAYOUT.VIEWBOX_WIDTH - turnWidth,
                  ),
                );
                const bars = barsForTurn(turn, { turnWidth });
                const slotWidth = turnWidth / bars.length;
                const barWidth = Math.min(
                  slotWidth,
                  CALL_TIMELINE_LAYOUT.MAX_WAVEFORM_BAR_WIDTH,
                  Math.max(
                    CALL_TIMELINE_LAYOUT.MIN_WAVEFORM_BAR_WIDTH,
                    slotWidth * CALL_TIMELINE_LAYOUT.WAVEFORM_BAR_WIDTH_RATIO,
                  ),
                );
                const slotInset = (slotWidth - barWidth) / 2;
                return bars.map((barHeightRatio, barIndex) => {
                  const barX = clampedStartX + barIndex * slotWidth + slotInset;
                  const barHeight = barHeightRatio * (lane.height - 8);
                  return (
                    <rect
                      key={`${turn.id}-${barIndex}`}
                      data-waveform-bar="true"
                      data-turn-id={turn.id}
                      x={barX}
                      y={lane.cy - barHeight / 2}
                      width={barWidth}
                      height={barHeight}
                      rx="1"
                      fill={turn.hasError ? dangerColor : laneColors[lane.role]}
                      opacity={turn.hasError ? 0.95 : 0.85}
                    />
                  );
                });
              })}
            {lane.role === LIVE_TURN_ROLE.SYSTEM && <title>{lane.label}</title>}
          </g>
        ),
      )}
    </>
  );
}
