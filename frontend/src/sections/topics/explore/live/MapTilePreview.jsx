import React from "react";
import PropTypes from "prop-types";
import { Box, useTheme } from "@mui/material";

// The Map tile in Explore: each group as a muted disc where the map puts
// it, sized by its sessions; the biggest group with a failing part in red
// and suggested groups as dashed rings. Drawn from the map's own read.

const W = 120;
const H = 48;
const PAD = 7;

/** Discs for the tile, from the map read's clusters (Other left out). */
export function tileDiscs(clusters) {
  const shown = (clusters ?? []).filter(
    (c) =>
      c.kind !== "other" &&
      c.size > 0 &&
      Array.isArray(c.centroid) &&
      !c.flags?.merged,
  );
  if (!shown.length) return [];
  const failing = shown
    .filter((c) => c.lobes?.length)
    .sort((a, b) => b.size - a.size)[0];
  const xs = shown.map((c) => c.centroid[0]);
  const ys = shown.map((c) => c.centroid[1]);
  const [x0, x1] = [Math.min(...xs), Math.max(...xs)];
  const [y0, y1] = [Math.min(...ys), Math.max(...ys)];
  const peak = Math.max(...shown.map((c) => c.size));
  return shown.map((c) => ({
    id: c.id,
    x: PAD + ((c.centroid[0] - x0) / (x1 - x0 || 1)) * (W - 2 * PAD),
    y: PAD + (1 - (c.centroid[1] - y0) / (y1 - y0 || 1)) * (H - 2 * PAD),
    r: 2 + 5 * Math.sqrt(c.size / peak),
    failing: c === failing,
    suggested: c.kind === "emerging",
  }));
}

export default function MapTilePreview({ clusters }) {
  const theme = useTheme();
  const discs = tileDiscs(clusters);
  if (!discs.length) return null;
  const mute = theme.palette.status.neutral.border;
  return (
    <Box
      component="svg"
      aria-hidden="true"
      data-testid="tile-map-preview"
      viewBox={`0 0 ${W} ${H}`}
      sx={{ height: H, width: "100%" }}
    >
      {discs.map((d) => (
        <circle
          key={d.id}
          cx={d.x.toFixed(1)}
          cy={d.y.toFixed(1)}
          r={d.r.toFixed(1)}
          fill={
            d.suggested
              ? "none"
              : d.failing
                ? theme.palette.status.danger.solid
                : mute
          }
          stroke={d.suggested ? mute : "none"}
          strokeDasharray={d.suggested ? "2 2" : undefined}
        />
      ))}
    </Box>
  );
}

MapTilePreview.propTypes = {
  clusters: PropTypes.array,
};
