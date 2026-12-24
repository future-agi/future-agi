import React from "react";
import PropTypes from "prop-types";
import { Alert, Button, Link } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";

import { paths } from "src/routes/paths";
import { billingDay } from "./planChange";

// What a scheduled cancellation ends, and when. The plans page undoes it here;
// the billing pages lead there. An older subscription does not end on Developer.
export default function PlanEndingNotice({
  data,
  isPlan = data?.is_v2_subscription === true,
  hasAddons = false,
  onKeep = null,
  isKeeping = false,
}) {
  if (data?.pending_cancel !== true) return null;
  const day = billingDay(data.cancel_at);
  const when = day ? `on ${day}` : "at the end of the paid period";

  return (
    <Alert
      severity="warning"
      data-testid="plan-ending-notice"
      sx={{ mb: 3 }}
      action={
        onKeep && (
          <Button
            color="inherit"
            size="small"
            disabled={isKeeping}
            onClick={onKeep}
            sx={{ whiteSpace: "nowrap" }}
          >
            Keep my plan
          </Button>
        )
      }
    >
      {isPlan
        ? `Your plan ends ${when}. You then move to Developer.`
        : `Your subscription ends ${when}.`}
      {hasAddons &&
        " Your add-ons stay on and are billed as before until that day."}
      {!onKeep && (
        <>
          {" "}
          <Link component={RouterLink} to={paths.dashboard.settings.pricing}>
            {isPlan ? "Keep my plan" : "See your plan"}
          </Link>
        </>
      )}
    </Alert>
  );
}

PlanEndingNotice.propTypes = {
  data: PropTypes.shape({
    is_v2_subscription: PropTypes.bool,
    pending_cancel: PropTypes.bool,
    cancel_at: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  }),
  isPlan: PropTypes.bool,
  hasAddons: PropTypes.bool,
  onKeep: PropTypes.func,
  isKeeping: PropTypes.bool,
};
