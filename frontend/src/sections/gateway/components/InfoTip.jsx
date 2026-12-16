import React from "react";
import PropTypes from "prop-types";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";

import Iconify from "src/components/iconify";

/**
 * A small ⓘ that holds the long form of a note on hover or focus, so the
 * page shows one short line instead of a paragraph.
 */
export default function InfoTip({ title, label, ...rest }) {
  return (
    <Tooltip title={title} arrow placement="top" describeChild>
      <IconButton
        size="small"
        aria-label={label}
        sx={{ p: 0.25, color: "text.disabled", verticalAlign: "middle" }}
        {...rest}
      >
        <Iconify icon="solar:info-circle-linear" width={14} />
      </IconButton>
    </Tooltip>
  );
}

InfoTip.propTypes = {
  title: PropTypes.node.isRequired,
  label: PropTypes.string.isRequired,
};
