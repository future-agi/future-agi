import PropTypes from "prop-types";
import { Alert, AlertTitle, Link } from "@mui/material";

/** The bank's page was left. The payment still waits there. */
export default function BankPaymentNotice({ url, onClose }) {
  return (
    <Alert
      severity="warning"
      role="status"
      onClose={onClose}
      data-testid="bank-payment-notice"
      sx={{ mb: 3 }}
    >
      <AlertTitle>Your bank still asks you to confirm a payment</AlertTitle>
      Until you confirm it, your plan stays as it is and nothing is charged.{" "}
      <Link href={url}>Go to the payment</Link>. If you have just confirmed it,
      this page shows it in about a minute.
    </Alert>
  );
}

BankPaymentNotice.propTypes = {
  url: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};
