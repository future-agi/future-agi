import React from "react";
import PropTypes from "prop-types";

import StatusBadge from "src/components/status-badge";

// Gateway states on the Future AGI StatusBadge, so a healthy provider and a
// passing span read the same way in light and dark.
const TONES = {
  healthy: { status: "passed", role: "success" },
  error: { status: "failed", role: "danger" },
  warning: { status: "canceled", role: "warning" },
  pending: { status: "running", role: "info" },
  neutral: { status: "unset", role: "neutral" },
  // Not enough data yet (e.g. Too few requests): an outlined ring, read as
  // "waiting", drawn in the secondary text colour so it shows on dark.
  idle: { status: "not_observed", role: "neutral" },
};

export const GATEWAY_STATUS_TONES = Object.keys(TONES);

export default function GatewayStatusChip({ tone, label, showIcon = true }) {
  const mapped = TONES[tone] || TONES.neutral;
  return (
    <StatusBadge
      status={mapped.status}
      role={mapped.role}
      label={label}
      dot={showIcon}
      sx={{
        pointerEvents: "none",
        ...(mapped.role === "neutral" && {
          "& .MuiTypography-root": { color: "text.secondary" },
        }),
        ...(tone === "idle" && {
          "& > [aria-hidden='true']": { borderColor: "text.secondary" },
        }),
      }}
    />
  );
}

GatewayStatusChip.propTypes = {
  tone: PropTypes.oneOf(GATEWAY_STATUS_TONES).isRequired,
  label: PropTypes.string.isRequired,
  showIcon: PropTypes.bool,
};
