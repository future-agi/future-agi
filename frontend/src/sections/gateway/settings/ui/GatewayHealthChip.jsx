import React from "react";
import PropTypes from "prop-types";

import { GatewayStatusChip } from "../../components/frame";

// The gateway's live status (the gateway list pings it on every read).
const STATUS_TONES = {
  healthy: { tone: "healthy", label: "Healthy" },
  connected: { tone: "healthy", label: "Healthy" },
  degraded: { tone: "warning", label: "Degraded" },
  unreachable: { tone: "error", label: "Unreachable" },
};

// Before any health check (checked false), a gateway that answered the list's
// read is Reachable: Healthy is the word for a health check's result.
const REACHABLE = { tone: "healthy", label: "Reachable" };

export default function GatewayHealthChip({ status, checked = true }) {
  const known =
    !checked && STATUS_TONES[status]?.label === "Healthy"
      ? REACHABLE
      : STATUS_TONES[status];
  return (
    <GatewayStatusChip
      tone={known?.tone || "neutral"}
      label={known?.label || status || "Unknown"}
    />
  );
}

GatewayHealthChip.propTypes = {
  status: PropTypes.string,
  checked: PropTypes.bool,
};
