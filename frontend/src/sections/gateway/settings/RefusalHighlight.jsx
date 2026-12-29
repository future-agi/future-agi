import React from "react";
import PropTypes from "prop-types";
import Chip from "@mui/material/Chip";

// The one deep-link highlight for Deny rules, Deny lists and Run guard: a
// 1px primary outline on the named container, plus an outlined chip.
export const REFUSAL_HIGHLIGHT_SX = {
  outline: "1px solid",
  outlineColor: "primary.main",
  outlineOffset: 2,
  borderRadius: 1,
};

export function NamedInRefusalChip({ sx }) {
  return (
    <Chip
      size="small"
      variant="outlined"
      label="Named in the refusal"
      sx={sx}
    />
  );
}

NamedInRefusalChip.propTypes = { sx: PropTypes.object };
