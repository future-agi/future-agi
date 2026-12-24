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

function Notice({ gatewayId }) {
  const { data } = useGatewayConfig(gatewayId, {
    meta: { errorHandled: true },
  });
  const isOff =
    data?.gateway_log_storage_mode === "off" ||
    data?.logging?.request_logging === false;
  if (!isOff) return null;

  return (
    <Alert severity="warning" data-testid="webhooks-log-storage-off">
      Request logging is off, so requests, errors, guardrails and budgets send
      no webhooks. Only Batch completed is sent. Check{" "}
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

Notice.propTypes = { gatewayId: PropTypes.string.isRequired };

/**
 * The gateway makes its webhook events from request logs, so without them the
 * webhooks on this page stay silent although each one reads Active.
 */
export default function LogStorageOffNotice() {
  const gatewayId = useContext(GatewayContext)?.gatewayId;
  return gatewayId ? <Notice gatewayId={gatewayId} /> : null;
}
