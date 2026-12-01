import React from "react";
import PropTypes from "prop-types";
import { Box, Chip, Tooltip } from "@mui/material";
import Iconify from "../iconify";
import {
  CONTENT_UNAVAILABLE_LABEL,
  CONTENT_UNAVAILABLE_SIDE_LABELS,
  knownUnavailableSides,
} from "./contentUnavailable";

// Shown when the API reports `content_unavailable` for a span, trace or
// session message: the stored preview is displayed because the full content
// could not be read. `compact` renders only the icon (for table cells).
const ContentUnavailableChip = ({
  sides,
  subject = "span",
  compact = false,
}) => {
  const known = knownUnavailableSides(sides);
  if (known.length === 0) {
    return null;
  }
  const which = known
    .map((side) => CONTENT_UNAVAILABLE_SIDE_LABELS[side])
    .join(" and ");
  const title = `The full ${which} of this ${subject} could not be loaded. The text shown is a shortened preview.`;
  if (compact) {
    return (
      <Tooltip title={title} arrow>
        <Box
          component="span"
          role="img"
          aria-label={CONTENT_UNAVAILABLE_LABEL}
          data-testid="content-unavailable-chip"
          sx={{
            display: "inline-flex",
            alignItems: "center",
            flexShrink: 0,
            color: "warning.main",
          }}
        >
          <Iconify icon="solar:danger-triangle-linear" width={14} />
        </Box>
      </Tooltip>
    );
  }
  return (
    <Tooltip title={title} arrow>
      <Chip
        size="small"
        color="warning"
        variant="outlined"
        icon={<Iconify icon="solar:danger-triangle-linear" width={14} />}
        label={CONTENT_UNAVAILABLE_LABEL}
        data-testid="content-unavailable-chip"
      />
    </Tooltip>
  );
};

ContentUnavailableChip.propTypes = {
  sides: PropTypes.arrayOf(PropTypes.string),
  subject: PropTypes.string,
  compact: PropTypes.bool,
};

export default ContentUnavailableChip;
