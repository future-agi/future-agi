import React from "react";
import PropTypes from "prop-types";
import { IconButton, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";

// The detail behind a one-line description: an ⓘ next to it whose tooltip
// holds the extra sentences, so pages say one line and the rest stays one
// hover (or focus) away. `label` names it for screen readers.
const InfoHint = ({ title, label = "More information", sx }) => (
  <Tooltip title={title} arrow>
    <IconButton
      size="small"
      aria-label={label}
      sx={{ p: 0.25, color: "text.secondary", verticalAlign: "middle", ...sx }}
    >
      <Iconify icon="solar:info-circle-linear" width={14} />
    </IconButton>
  </Tooltip>
);

InfoHint.propTypes = {
  title: PropTypes.node.isRequired,
  label: PropTypes.string,
  sx: PropTypes.object,
};

export default InfoHint;
