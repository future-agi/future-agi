import { Chip } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { DEFAULT_KEY_ACCESS, keyAccessLabel, keyKindLabel } from "./keyScopes";

// Named only when a key may do less than its owner (full access is the rule),
// or, where the caller passes the type, when it is not a personal key.
export default function KeyAccessChip({ scope, type, sx }) {
  const kind = keyKindLabel(type);
  if (!kind && (!scope || scope === DEFAULT_KEY_ACCESS)) return null;
  return (
    <Chip
      label={kind ?? keyAccessLabel(scope)}
      variant="outlined"
      size="small"
      sx={{ ml: 0.5, flexShrink: 0, ...sx }}
    />
  );
}

KeyAccessChip.propTypes = {
  scope: PropTypes.string,
  type: PropTypes.string,
  sx: PropTypes.object,
};
