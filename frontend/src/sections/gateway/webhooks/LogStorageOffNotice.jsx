import React, { useContext } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Link from "@mui/material/Link";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import { GatewayContext } from "../context/GatewayContext";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";

// Org config > Security holds the request log storage mode.
const LOG_STORAGE_HREF = `${paths.dashboard.gateway.settings}?tab=org-config&section=security`;

function Notice({ gatewayId, children, testId }) {
  const { data } = useGatewayConfig(gatewayId, {
    meta: { errorHandled: true },
  });
  // Log storage mode "off" only stops storing request logs; webhooks and alert
  // emails are still sent unless the gateway itself has request logging off.
  const isOff =
    data?.gateway_log_storage_mode !== "off" &&
    data?.logging?.request_logging === false;
  if (!isOff) return null;

  return (
    <Alert severity="warning" data-testid={testId}>
      {children} Check{" "}
      <Link
        color="text.link"
        component={RouterLink}
        href={LOG_STORAGE_HREF}
        underline="hover"
        fontWeight="fontWeightMedium"
      >
        Gateway settings
      </Link>
      .
    </Alert>
  );
}

Notice.propTypes = {
  gatewayId: PropTypes.string.isRequired,
  children: PropTypes.node.isRequired,
  testId: PropTypes.string.isRequired,
};

/**
 * When the gateway itself has request logging off (not merely log storage
 * mode "off"), its webhook and alert-email events are not produced, so they
 * stay silent although each one reads Active. `children` says what is not sent;
 * the default is the webhooks'.
 */
export default function LogStorageOffNotice({
  children = "Request logging is off, so requests, errors, guardrails and budgets send no webhooks. Only Batch completed is sent.",
  testId = "webhooks-log-storage-off",
}) {
  const gatewayId = useContext(GatewayContext)?.gatewayId;
  return gatewayId ? (
    <Notice gatewayId={gatewayId} testId={testId}>
      {children}
    </Notice>
  ) : null;
}

LogStorageOffNotice.propTypes = {
  children: PropTypes.node,
  testId: PropTypes.string,
};
