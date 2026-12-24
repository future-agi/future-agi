import { Chip } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { DEFAULT_KEY_ACCESS, keyAccessLabel } from "./keyScopes";

// Named only when a key may do less than its owner: full access is the rule.
export default function KeyAccessChip({ scope }) {
  if (!scope || scope === DEFAULT_KEY_ACCESS) return null;
  return (
    <Chip
      label={keyAccessLabel(scope)}
      variant="outlined"
      size="small"
      sx={{ ml: 0.5, flexShrink: 0 }}
    />
  );
}

KeyAccessChip.propTypes = {
  scope: PropTypes.string,
};
