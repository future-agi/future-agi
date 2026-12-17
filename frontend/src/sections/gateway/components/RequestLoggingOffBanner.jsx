import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Link from "@mui/material/Link";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

/**
 * Shown on Gateway Overview, Logs, Analytics, and Monitoring when request
 * logging is off so operators know why new requests are not stored and where
 * to inspect or change the setting.
 */
export default function RequestLoggingOffBanner({ logging, sx }) {
  const isOff =
    logging?.request_logging === false || logging?.storage_mode === "off";
  if (!isOff) return null;

  return (
    <Alert
      severity="info"
      data-testid="request-logging-off-banner"
      sx={sx}
    >
      Request logging is off, so new requests aren&apos;t stored. Check{" "}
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
  }),
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
};
