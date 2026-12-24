import React from "react";
import PropTypes from "prop-types";
import { Alert } from "@mui/material";

// The older plans are add-ons on top of Pay-as-you-go. A contract can be named
// "enterprise" too, but it is a plan of its own.
const OLD_ADDONS = ["boost", "scale", "enterprise"];

// What ends, and when, while a cancellation is scheduled.
export default function PendingCancelNotice({
  overview = null,
  hasAddons = false,
  action = null,
  sx,
}) {
  if (!overview?.pending_cancel) return null;

  const isAddon =
    OLD_ADDONS.includes(overview.plan) && overview.is_pricing_v2 !== true;
  const name = [overview.plan_display_name, isAddon ? "add-on" : "plan"]
    .filter(Boolean)
    .join(" ");
  // The billing period ends at a UTC day.
  const until = overview.cancel_at
    ? new Date(overview.cancel_at).toLocaleDateString("en-US", {
        timeZone: "UTC",
        dateStyle: "medium",
      })
    : "the end of the paid period";

  return (
    <Alert
      severity="warning"
      action={action}
      sx={sx}
      data-testid="pending-cancel-notice"
    >
      Your {name} stays active until {until} and does not renew.
      {overview.is_v2_subscription === true && " You then move to Developer."}
      {hasAddons &&
        " Your add-ons stay on and are billed as before until that day."}
    </Alert>
  );
}

PendingCancelNotice.propTypes = {
  overview: PropTypes.shape({
    plan: PropTypes.string,
    plan_display_name: PropTypes.string,
    is_pricing_v2: PropTypes.bool,
    is_v2_subscription: PropTypes.bool,
    pending_cancel: PropTypes.bool,
    cancel_at: PropTypes.string,
  }),
  hasAddons: PropTypes.bool,
  action: PropTypes.node,
  sx: PropTypes.object,
};
