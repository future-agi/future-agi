import React from "react";
import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import { partialNote } from "./whatChanged";

/**
 * Said wherever the last two weeks' changes are listed or counted, when they
 * were read without a part of a lane whose read was too big ("Speech changes
 * not checked: too much data"): the list, or the count, may lack changes
 * there. Nothing when every part was checked.
 */
export default function PartialNote({ parts = [], sx = null, ...rest }) {
  const note = partialNote(parts);
  if (!note) return null;
  return (
    <Typography
      variant="s3"
      component="p"
      sx={{ m: 0, color: "text.tertiary", ...sx }}
      {...rest}
    >
      {note}
    </Typography>
  );
}

PartialNote.propTypes = {
  /** The unchecked parts as useRecentChanges names them (`partial`). */
  parts: PropTypes.arrayOf(PropTypes.string),
  sx: PropTypes.object,
};
