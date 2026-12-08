import React from "react";
import PropTypes from "prop-types";
import { Box, Chip, Tooltip } from "@mui/material";
import Iconify from "../iconify";
import {
  CONTENT_UNAVAILABLE_LABEL,
  CONTENT_UNAVAILABLE_SIDE_LABELS,
  CONTENT_UNAVAILABLE_VALUE,
  knownUnavailableSides,
} from "./contentUnavailable";

// Shown when the API reports `content_unavailable` for a span, trace or
// session message: the stored preview is displayed because the full content
// could not be read. `compact` renders only the icon (for table cells).
// `previewShown={false}` is for surfaces that hide the preview instead of
// showing it: the label and title then do not mention a preview.
const ContentUnavailableChip = ({
  sides,
  subject = "span",
  compact = false,
  previewShown = true,
}) => {
  const known = knownUnavailableSides(sides);
  if (known.length === 0) {
    return null;
  }
  const which = known
    .map((side) => CONTENT_UNAVAILABLE_SIDE_LABELS[side])
    .join(" and ");
  const title = previewShown
    ? `The full ${which} of this ${subject} could not be loaded. The text shown is a shortened preview.`
    : `The full ${which} of this ${subject} could not be loaded.`;
  const label = previewShown
    ? CONTENT_UNAVAILABLE_LABEL
    : CONTENT_UNAVAILABLE_VALUE;
  if (compact) {
    return (
      <Tooltip title={title} arrow>
        <Box
          component="span"
          role="img"
          aria-label={label}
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
        label={label}
        data-testid="content-unavailable-chip"
      />
    </Tooltip>
  );
};

ContentUnavailableChip.propTypes = {
  sides: PropTypes.arrayOf(PropTypes.string),
  subject: PropTypes.string,
  compact: PropTypes.bool,
  previewShown: PropTypes.bool,
};

export default ContentUnavailableChip;
