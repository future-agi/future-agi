import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Link from "@mui/material/Link";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

/**
 * Shown on Gateway Logs, Analytics, Monitoring, and Overview when the gateway
 * explicitly reports request logging disabled so buyers immediately know why
 * new requests are not stored and where to inspect or change the setting.
 */
export default function RequestLoggingOffBanner({
  logging,
  storageMode,
  message = "Request logging is off, so new requests aren't stored.",
  sx,
}) {
  const isOff =
    logging?.request_logging === false ||
    logging?.storage_mode === "off" ||
    storageMode === "off";
  if (!isOff) return null;

  return (
    <Alert severity="info" data-testid="request-logging-off-banner" sx={sx}>
      {message} Check{" "}
      <Link
        color="text.link"
        component={RouterLink}
        href={`${paths.dashboard.gateway.settings}?section=logging`}
        underline="hover"
        fontWeight="fontWeightMedium"
      >
        Gateway settings
      </Link>
      .
    </Alert>
  );
}

RequestLoggingOffBanner.propTypes = {
  logging: PropTypes.shape({
    request_logging: PropTypes.bool,
    storage_mode: PropTypes.string,
  }),
  storageMode: PropTypes.string,
  message: PropTypes.string,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
};
