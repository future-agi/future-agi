import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Iconify from "src/components/iconify";

export const RECAPTCHA_UNAVAILABLE_MESSAGE =
  "Verification could not load. Check your connection and any ad or script blocker that may stop reCAPTCHA, then try again.";

// Shown when no reCAPTCHA token could be obtained, or the server refused it.
// The request is never sent without a token, so the user needs a way to retry.
export default function RecaptchaAlert({ onRetry, disabled }) {
  return (
    <Alert
      icon={
        <Iconify icon="solar:danger-triangle-linear" color="status.danger.fg" />
      }
      severity="error"
      action={
        <Button
          color="inherit"
          size="small"
          disabled={disabled}
          onClick={onRetry}
        >
          Try again
        </Button>
      }
    >
      {RECAPTCHA_UNAVAILABLE_MESSAGE}
    </Alert>
  );
}

RecaptchaAlert.propTypes = {
  disabled: PropTypes.bool,
  onRetry: PropTypes.func.isRequired,
};
