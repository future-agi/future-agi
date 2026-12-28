import React from "react";
import PropTypes from "prop-types";
import { Alert, AlertTitle, CircularProgress, Link } from "@mui/material";

// Back from the card page the plan is not there yet: the server still has to
// charge the card and switch the plan. Says so until the page shows the plan.
// Once it is late the page cannot know why, so it names what the person can do.
// `isDone`: the server has switched the plan, only this page does not show it.
// `planOfOthers`: a colleague, or this person in another window, has bought it.
export default function PlanSetupNotice({ isLate, isDone, planOfOthers }) {
  if (planOfOthers) {
    return (
      <Alert
        severity="info"
        role="status"
        icon={<CircularProgress size={20} color="inherit" aria-hidden />}
        data-testid="plan-setup-notice"
        sx={{ mb: 3 }}
      >
        <AlertTitle>{`${planOfOthers} is being set up`}</AlertTitle>
        Somebody in your organization has just bought it. It appears here when
        it is ready, so you do not need to buy a plan.
      </Alert>
    );
  }
  if (isLate && !isDone) {
    return (
      <Alert
        severity="warning"
        role="status"
        data-testid="plan-setup-notice"
        sx={{ mb: 3 }}
      >
        <AlertTitle>Your plan is not ready yet</AlertTitle>
        This takes longer than usual. Your new plan appears here when it is
        ready. You can also choose the same plan and billing period again. This
        does not buy it twice: it takes you to your bank if the payment needs
        your confirmation, or tells you if your card was refused. If your plan
        is still the old one in half an hour, write to{" "}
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
      <AlertTitle>
        {isDone
          ? "Your new plan is active"
          : "Your card is saved. We are setting up your plan."}
      </AlertTitle>
      {isDone
        ? "This page is still loading it. If you see the old plan for more than a minute, load the page again."
        : "This can take up to a minute. Your new plan appears here when it is ready."}
    </Alert>
  );
}

PlanSetupNotice.propTypes = {
  isLate: PropTypes.bool,
  isDone: PropTypes.bool,
  planOfOthers: PropTypes.string,
};
