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
export default function RequestLoggingOffBanner({ logging, storageMode, sx }) {
  const isOff =
    logging?.request_logging === false ||
    logging?.storage_mode === "off" ||
    storageMode === "off";
  if (!isOff) return null;

  const contentMode =
    typeof logging?.content_mode === "string" && logging.content_mode.trim()
      ? logging.content_mode.trim()
      : null;

  return (
    <Alert
      severity="info"
      data-testid="request-logging-off-banner"
      sx={sx}
    >
      Request logging is off: requests are not stored.
      {contentMode ? ` Mode: ${contentMode}.` : ""}{" "}
      Check{" "}
      <Link
        component={RouterLink}
        href={paths.dashboard.gateway.settings}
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
    content_mode: PropTypes.string,
  }),
  storageMode: PropTypes.string,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
};
