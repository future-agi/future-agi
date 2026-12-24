import React from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";
import { copyText } from "../models/copyText";

// A raw id never shows as content (A6): it sits behind this action. The
// accessible name says which row it belongs to.
export default function CopyReference({ value, label }) {
  if (value == null || value === "") return null;
  return (
    <Button
      size="small"
      variant="outlined"
      aria-label={label ? `Copy reference for ${label}` : "Copy reference"}
      onClick={() => copyText(String(value), "Reference copied")}
      sx={{ minWidth: 0, px: 0.75 }}
    >
      Copy reference
    </Button>
  );
}
CopyReference.propTypes = {
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  label: PropTypes.string,
};
