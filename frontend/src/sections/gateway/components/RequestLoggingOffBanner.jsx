import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Link from "@mui/material/Link";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  isRequestLoggingExplicitlyOn,
  isRequestLoggingOff,
} from "../onboarding/requestCounter";

/**
 * Shown on Gateway Logs, Analytics, Monitoring, and Overview when:
 * 1. The gateway explicitly reports request logging disabled ("Request logging
 *    is off"), OR
 * 2. Request logging is enabled and gateway traffic has been observed via
 *    counters or API key activity, yet no request logs have arrived ("Logs not
 *    arriving").
 */
export default function RequestLoggingOffBanner({
  logging,
  storageMode,
  logCount,
  gatewayRequestCount = 0,
  hasKeyActivity = false,
  logsNotArriving,
  sx,
}) {
  const isOff = isRequestLoggingOff(logging, storageMode);
  if (isOff) {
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

  const observedCount =
    Number.isSafeInteger(Number(gatewayRequestCount)) &&
    Number(gatewayRequestCount) > 0
      ? Number(gatewayRequestCount)
      : 0;
  const shouldWarnNotArriving =
    logsNotArriving === true ||
    (isRequestLoggingExplicitlyOn(logging, storageMode) &&
      logCount === 0 &&
      (observedCount > 0 || Boolean(hasKeyActivity)));

  if (!shouldWarnNotArriving) return null;

  const trafficDetail =
    observedCount > 0
      ? `the gateway has counted ${observedCount.toLocaleString()} ${observedCount === 1 ? "request" : "requests"}, but no request logs have arrived yet.`
      : "gateway API key activity was detected, but no request logs have arrived yet.";

  return (
    <Alert
      severity="warning"
      data-testid="logs-not-arriving-banner"
      sx={sx}
    >
      Logs not arriving: {trafficDetail} Check{" "}
      <Link
        component={RouterLink}
        href={paths.dashboard.gateway.settings}
        underline="hover"
        fontWeight="fontWeightMedium"
      >
        Gateway settings
      </Link>{" "}
      or{" "}
      <Link
        component={RouterLink}
        href={paths.dashboard.settings.deploymentHealth}
        underline="hover"
        fontWeight="fontWeightMedium"
      >
        Deployment health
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
  logCount: PropTypes.number,
  gatewayRequestCount: PropTypes.number,
  hasKeyActivity: PropTypes.bool,
  logsNotArriving: PropTypes.bool,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
};
