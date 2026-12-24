import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Alert, AlertTitle, CircularProgress, Link } from "@mui/material";

const LATE_AFTER_MS = 60_000;

// Back from the card page the plan is not there yet: the server still has to
// charge the card and switch the plan. Says so until the page shows the plan.
export default function PlanSetupNotice({ since }) {
  const [isLate, setIsLate] = useState(false);

  useEffect(() => {
    const timer = setTimeout(
      () => setIsLate(true),
      since + LATE_AFTER_MS - Date.now(),
    );
    return () => clearTimeout(timer);
  }, [since]);

  if (isLate) {
    return (
      <Alert
        severity="warning"
        role="status"
        data-testid="plan-setup-notice"
        sx={{ mb: 3 }}
      >
        <AlertTitle>Your plan is not ready yet</AlertTitle>
        This takes longer than usual. Please do not buy it again. Your new plan
        appears here when it is ready. If your plan is still the old one in half
        an hour, write to{" "}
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
  since: PropTypes.number.isRequired,
};
