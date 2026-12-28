import { useMemo } from "react";
import { alpha } from "@mui/material/styles";

import {
  CALL_LANE_ID,
  CALL_MARKER_KIND,
  CALL_TIMELINE_LAYOUT,
  LIVE_TURN_ROLE,
} from "../callPlayer.constants";
import type {
  CallLaneRow,
  CallMarker,
  HandoffMarker,
  PauseMarker,
} from "./callPlayer.types";
import useCallColors from "./useCallColors";

interface TimelineMarkersProps {
  markers: CallMarker[];
  laneRows: CallLaneRow[];
  svgHeight: number;
  activeMarkerId: string | null;
  onSelectMarker: (marker: CallMarker) => void;
  toX: (seconds: number) => number;
}

export default function TimelineMarkers({
  markers,
  laneRows,
  svgHeight,
  activeMarkerId,
  onSelectMarker,
  toX,
}: TimelineMarkersProps) {
  const { markerColors } = useCallColors();
  const lanesBodyHeight = Math.max(
    0,
    svgHeight -
      CALL_TIMELINE_LAYOUT.LANE_GAP -
      CALL_TIMELINE_LAYOUT.TOP_PADDING,
  );

  const rowByLaneId = useMemo(
    () => new Map(laneRows.map((row) => [row.id, row])),
    [laneRows],
  );

  return (
    <>
      {markers
        .filter(
          (marker): marker is PauseMarker =>
            marker.kind === CALL_MARKER_KIND.PAUSE,
        )
        .map((marker) => (
          <rect
            key={marker.id}
            x={toX(marker.at)}
            y={CALL_TIMELINE_LAYOUT.TOP_PADDING}
            width={Math.max(3, toX(marker.to) - toX(marker.at))}
            height={lanesBodyHeight}
            fill={alpha(markerColors[CALL_MARKER_KIND.PAUSE], 0.14)}
          >
            <title>{marker.label}</title>
          </rect>
        ))}

      {markers
        .filter(
          (marker): marker is HandoffMarker =>
            marker.kind === CALL_MARKER_KIND.HANDOFF ||
            marker.kind === CALL_MARKER_KIND.RETURN,
        )
        .map((marker, markerIndex, allHandoffs) => {
          const offsetX =
            6 *
            allHandoffs
              .slice(0, markerIndex)
              .filter(
                (earlier) =>
                  earlier.kind === marker.kind &&
                  Math.abs(earlier.at - marker.at) < 0.4,
              ).length;
          const fromRow = rowByLaneId.get(marker.fromLaneId);
          const toRow = rowByLaneId.get(marker.toLaneId);
          if (!fromRow || !toRow || fromRow.id === toRow.id) return null;
          const downward = toRow.y > fromRow.y;
          const yStart = downward ? fromRow.y + fromRow.height : fromRow.y;
          const yTip = downward
            ? toRow.cy - CALL_TIMELINE_LAYOUT.WORKER_BAR_HEIGHT / 2
            : toRow.y + toRow.height;
          const direction = downward ? 1 : -1;
          const arrowColor = markerColors[marker.kind];
          const lineX = toX(marker.at) + offsetX;
          const isSelected = activeMarkerId === marker.id;
          return (
            <g
              key={marker.id}
              data-testid="call-handoff-arrow"
              data-handoff-kind={marker.kind}
              data-active={isSelected ? "true" : "false"}
              role="button"
              tabIndex={0}
              aria-label={marker.label}
              onClick={(event) => {
                event.stopPropagation();
                onSelectMarker(marker);
              }}
              onKeyDown={(event) => {
                if (event.key === "Enter" || event.key === " ") {
                  event.preventDefault();
                  event.stopPropagation();
                  onSelectMarker(marker);
                }
              }}
              style={{ cursor: "pointer" }}
            >
              <line
                x1={lineX}
                x2={lineX}
                y1={yStart}
                y2={yTip - direction * 4}
                stroke={arrowColor}
                strokeWidth={isSelected ? "2.25" : "1.5"}
                strokeDasharray={
                  marker.kind === CALL_MARKER_KIND.RETURN ? "3 3" : undefined
                }
              />
              <path
                d={`M${lineX} ${yTip} l-3.5 ${-direction * 6} h7 z`}
                fill={arrowColor}
              >
                <title>{marker.label}</title>
              </path>
            </g>
          );
        })}

      {markers
        .filter(
          (marker) =>
            marker.kind === CALL_MARKER_KIND.FLAG ||
            marker.kind === CALL_MARKER_KIND.CUTIN ||
            marker.kind === CALL_MARKER_KIND.TOOL,
        )
        .map((marker) => {
          const isToolDot = marker.kind === CALL_MARKER_KIND.TOOL;
          const ownerRow = marker.laneId
            ? rowByLaneId.get(marker.laneId)
            : rowByLaneId.get(CALL_LANE_ID.AGENT);
          if (isToolDot && ownerRow?.role === LIVE_TURN_ROLE.WORKER) {
            return null;
          }
          const dotY = isToolDot
            ? (ownerRow?.y ?? CALL_TIMELINE_LAYOUT.TOP_PADDING) +
              (ownerRow?.height ?? CALL_TIMELINE_LAYOUT.MAIN_LANE_HEIGHT) +
              2
            : 9;
          const markerColor = markerColors[marker.kind];
          return (
            <g key={marker.id}>
              {!isToolDot && (
                <line
                  x1={toX(marker.at)}
                  x2={toX(marker.at)}
                  y1={CALL_TIMELINE_LAYOUT.TOP_PADDING - 4}
                  y2={svgHeight - 4}
                  stroke={markerColor}
                  strokeWidth="1.5"
                  strokeDasharray="3 3"
                />
              )}
              <circle
                cx={toX(marker.at)}
                cy={dotY}
                r={isToolDot ? "3.5" : "5"}
                fill={markerColor}
              >
                <title>{marker.label}</title>
              </circle>
            </g>
          );
        })}
    </>
  );
}
