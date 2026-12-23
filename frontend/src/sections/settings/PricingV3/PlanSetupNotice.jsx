import React from "react";
import PropTypes from "prop-types";
import { Alert, AlertTitle, CircularProgress, Link } from "@mui/material";

// Back from the card page the plan is not there yet: the server still has to
// charge the card and switch the plan. Says so until the answer is there.
export default function PlanSetupNotice({ isLate = false }) {
  if (isLate) {
    return (
      <Alert
        severity="warning"
        role="status"
        data-testid="plan-setup-notice"
        sx={{ mb: 3 }}
      >
        <AlertTitle>Your plan is not ready yet</AlertTitle>
        This takes longer than usual. Please do not buy it again. Open this page
        again in a few minutes, and if your plan is still the old one, write to{" "}
        <Link href="mailto:support@futureagi.com">support@futureagi.com</Link>.
      </Alert>
    );
  }

  return (
    <Alert
      severity="info"
      role="status"
      icon={<CircularProgress size={20} color="inherit" aria-hidden />}
      data-testid="plan-setup-notice"
      sx={{ mb: 3 }}
    >
      <AlertTitle>Your card is saved. We are setting up your plan.</AlertTitle>
      This can take up to a minute. Your new plan appears here when it is ready.
    </Alert>
  );
}

PlanSetupNotice.propTypes = {
  isLate: PropTypes.bool,
};
