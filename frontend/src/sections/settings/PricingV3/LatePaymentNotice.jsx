import React from "react";
import PropTypes from "prop-types";
import { Alert } from "@mui/material";

/**
 * A bank payment that arrived after its change of the plan had ended. The server
 * sends it for some days: the plan was set for it, or the amount is a credit.
 */
export default function LatePaymentNotice({ payment = null }) {
  if (!payment?.paid_for) return null;

  return (
    <Alert
      severity={payment.is_plan_set ? "success" : "info"}
      data-testid="late-payment-notice"
      sx={{ mb: 3 }}
    >
      {payment.is_plan_set
        ? `Your bank payment has arrived. ${payment.paid_for} is on now, and nothing else was charged for it.`
        : `Your bank payment of ${payment.amount} for ${payment.paid_for} arrived after that change had ended. The amount is a credit on your account and pays your next invoices.`}
    </Alert>
  );
}

LatePaymentNotice.propTypes = {
  payment: PropTypes.shape({
    paid_for: PropTypes.string,
    amount: PropTypes.string,
    is_plan_set: PropTypes.bool,
  }),
};
