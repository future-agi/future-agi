import { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { Alert, AlertTitle, Box, Button } from "@mui/material";
import { replayBlockProps } from "src/utils/replay-block";

/** A payment waits for the customer's yes at the bank. Nothing is charged before. */
export default function BankPaymentNotice({
  payment,
  onClose,
  isShownAtOnce = false,
}) {
  const ref = useRef(null);

  // Asked for further down the page, the answer stands at its top.
  useEffect(() => {
    if (isShownAtOnce) ref.current?.scrollIntoView?.({ block: "center" });
  }, [payment, isShownAtOnce]);

  return (
    <Alert
      ref={ref}
      severity="warning"
      role="status"
      onClose={onClose}
      data-testid="bank-payment-notice"
      sx={{ mb: 3 }}
    >
      <AlertTitle>
        {`Your bank wants you to confirm the payment for your ${payment.addon ? "add-on" : "plan"}`}
      </AlertTitle>
      Until you confirm it, nothing is charged and your plan stays as it is. You
      are not charged twice, also when you have just confirmed your card. If you
      have already confirmed this payment, this page shows it in about a minute.
      {/* A tab of its own: the payment provider's page has no way back. */}
      <Box mt={1}>
        <Button
          {...replayBlockProps()}
          color="inherit"
          variant="outlined"
          size="small"
          href={payment.url}
          target="_blank"
          rel="noopener noreferrer"
        >
          Go to the payment
        </Button>
      </Box>
    </Alert>
  );
}

BankPaymentNotice.propTypes = {
  payment: PropTypes.shape({
    url: PropTypes.string.isRequired,
    addon: PropTypes.string,
  }).isRequired,
  onClose: PropTypes.func.isRequired,
  /** Scrolls the page to the notice. */
  isShownAtOnce: PropTypes.bool,
};
