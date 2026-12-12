import React from "react";
import PropTypes from "prop-types";
import Chip from "@mui/material/Chip";

/** Marks a model served by the user's Connected Accounts (pooled). */
export default function ConnectedAccountBadge({
  label = "Connected · Pooled",
  sx,
}) {
  return (
    <Chip
      size="small"
      variant="outlined"
      color="primary"
      label={label}
      data-testid="connected-account-badge"
      sx={sx}
    />
  );
}

ConnectedAccountBadge.propTypes = {
  label: PropTypes.string,
  sx: PropTypes.object,
};
