import React from "react";
import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import { partialNote, unreadNote } from "./whatChanged";

/**
 * Said wherever the last two weeks' changes are listed or counted, when they
 * were read without a part of a lane whose read was too big ("Speech changes
 * not checked: too much data"): the list, or the count, may lack changes
 * there. With `short`, the two weeks could not be read at all, and it names
 * the lanes that failed ("Prompt changes of the last 14 days could not be
 * read"). Nothing when every part was checked.
 */
export default function PartialNote({
  parts = [],
  short = false,
  unread = [],
  sx = null,
  ...rest
}) {
  const note = short ? unreadNote(unread) : partialNote(parts);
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
  /** Whether the two weeks could not be read (`short`). */
  short: PropTypes.bool,
  /** The lanes that could not be read (`unread`). */
  unread: PropTypes.arrayOf(PropTypes.string),
  sx: PropTypes.object,
};
