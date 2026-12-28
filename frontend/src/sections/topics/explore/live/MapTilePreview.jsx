import React from "react";
import PropTypes from "prop-types";
import { Box, useTheme } from "@mui/material";
import { TILE, tileDiscs, tileDots } from "./mapLayers";

// The Map tile in Explore: each group as a muted disc where the map puts
// it, sized by its sessions; the biggest group with a failing part in red
// and suggested groups as dashed rings. Drawn from the map's own read.
// Given the read's dots and a height (a dashboard's map widget), it draws
// the map small instead: every dot where the map puts it, the failing
// part's in red.

const { W, H } = TILE;

export default function MapTilePreview({ clusters, points = null, height }) {
  const theme = useTheme();
  const mute = theme.palette.status.neutral.border;
  const dots = height ? tileDots(clusters, points, height) : [];
  if (dots.length)
    return (
      <Box
        component="svg"
        aria-hidden="true"
        data-testid="map-preview-dots"
        viewBox={`0 0 ${TILE.DOTS_W} ${height}`}
        sx={{ height, width: "100%" }}
      >
        {dots.map((d) => (
          <circle
            key={d.id}
            cx={d.x.toFixed(1)}
            cy={d.y.toFixed(1)}
            r={2.5}
            fill={d.failing ? theme.palette.status.danger.solid : mute}
          />
        ))}
      </Box>
    );
  const discs = tileDiscs(clusters);
  if (!discs.length) return null;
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
  // The read's dots, drawn when a `height` (px) is given.
  points: PropTypes.array,
  height: PropTypes.number,
};
