import type { ReactNode } from "react";
import { Box, Stack, Typography } from "@mui/material";

import { CALL_MARKER_KIND, CALL_PLAYER_COPY } from "../callPlayer.constants";
import { formatCallTime } from "../callTimeline";
import type { CallMarker } from "./callPlayer.types";
import useCallColors from "./useCallColors";

interface CallMomentsProps {
  markers: CallMarker[];
  activeMarkerId: string | null;
  onSelectMarker: (marker: CallMarker) => void;
  footer: ReactNode;
}

export default function CallMoments({
  markers,
  activeMarkerId,
  onSelectMarker,
  footer,
}: CallMomentsProps) {
  const { markerColors } = useCallColors();

  return (
    <Box data-testid="call-moments-panel" sx={{ p: 2.5 }}>
      <Typography
        sx={{
          typography: "s3",
          fontWeight: 600,
          color: "text.tertiary",
          mb: 0.75,
        }}
      >
        {CALL_PLAYER_COPY.momentsHeading}
      </Typography>
      {markers.length === 0 ? (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {CALL_PLAYER_COPY.momentsEmpty}
        </Typography>
      ) : (
        <Stack spacing={0.25}>
          {markers.map((marker) => {
            const isSelected = activeMarkerId === marker.id;
            const previewText =
              marker.kind === CALL_MARKER_KIND.HANDOFF ||
              marker.kind === CALL_MARKER_KIND.RETURN
                ? marker.reason || ""
                : marker.kind === CALL_MARKER_KIND.PAUSE ||
                    marker.kind === CALL_MARKER_KIND.CUTIN
                  ? marker.textPreview || ""
                  : "";
            const showPreview = Boolean(previewText);
            return (
              <Stack
                key={marker.id}
                data-testid={`call-moment-${marker.kind}`}
                data-active={isSelected ? "true" : "false"}
                direction="row"
                alignItems="baseline"
                spacing={1.25}
                role="button"
                tabIndex={0}
                onClick={() => onSelectMarker(marker)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    onSelectMarker(marker);
                  }
                }}
                sx={{
                  py: 0.875,
                  px: 1,
                  borderRadius: 1,
                  cursor: "pointer",
                  bgcolor: isSelected ? "action.selected" : undefined,
                  "&:hover": { bgcolor: "action.hover" },
                }}
              >
                <Box
                  sx={{
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    bgcolor: markerColors[marker.kind],
                    flexShrink: 0,
                    alignSelf: "center",
                  }}
                />
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    fontVariantNumeric: "tabular-nums",
                    width: 36,
                    flexShrink: 0,
                  }}
                >
                  {formatCallTime(marker.at)}
                </Typography>
                <Typography
                  sx={{
                    typography: "s1",
                    fontWeight: 600,
                    color:
                      marker.kind === CALL_MARKER_KIND.FLAG
                        ? "status.danger.fg"
                        : "text.primary",
                    flexShrink: 0,
                  }}
                >
                  {marker.label}
                </Typography>
                {showPreview && (
                  <Typography
                    noWrap
                    sx={{
                      typography: "s3",
                      color: "text.secondary",
                      minWidth: 0,
                    }}
                  >
                    {previewText}
                  </Typography>
                )}
              </Stack>
            );
          })}
        </Stack>
      )}
      {footer}
    </Box>
  );
}
