import React from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { oddsTiles } from "./whyApi";

// How sure, in numbers: the chance that noise alone made the gap, and its
// likely range (or, with nothing that moved, the normal range). Each label
// has an ⓘ with the method, which the keyboard reaches too. With no odds in
// the snapshot there are no tiles.

function TileLabel({ label, tip }) {
  return (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "center", gap: 0.25 }}
    >
      {label}
      <Tooltip title={tip} describeChild arrow>
        <IconButton
          size="small"
          aria-label={`How we work out the ${label.toLowerCase()}`}
          sx={{ p: 0.25, color: "text.disabled" }}
        >
          <Iconify icon="solar:info-circle-linear" width={12} />
        </IconButton>
      </Tooltip>
    </Box>
  );
}

TileLabel.propTypes = {
  label: PropTypes.string.isRequired,
  tip: PropTypes.string.isRequired,
};

export default function NumberTiles({ result }) {
  const tiles = oddsTiles(result);
  if (!tiles.length) return null;
  return (
    <Box
      component="dl"
      data-testid="why-number-tiles"
      sx={{
        display: "grid",
        gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 156px), 1fr))",
        maxWidth: 464,
        m: 0,
        mt: 1.5,
        pl: { xs: 0, sm: 5 },
        gap: 2,
      }}
    >
      {tiles.map((tile) => (
        <Box key={tile.key} sx={{ display: "flex", flexDirection: "column" }}>
          <Typography variant="s1" component="dt" color="text.secondary">
            <TileLabel label={tile.label} tip={tile.tooltip} />
          </Typography>
          <Typography
            component="dd"
            variant="l3"
            sx={{
              order: -1,
              m: 0,
              fontWeight: 600,
              fontVariantNumeric: "tabular-nums",
              overflowWrap: "anywhere",
            }}
          >
            {tile.value}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}

NumberTiles.propTypes = {
  /** The explanation's snapshot (`result`). */
  result: PropTypes.object,
};
