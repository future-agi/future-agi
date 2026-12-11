import React from "react";
import PropTypes from "prop-types";
import { Alert, LinkBtn } from "src/sections/auth/signal/parts";

export const RECAPTCHA_UNAVAILABLE_MESSAGE =
  "Verification could not load. Check your connection and any ad or script blocker that may stop reCAPTCHA, then try again.";

// Shown when no reCAPTCHA token could be obtained, or the server refused it.
// The request is never sent without a token, so the user needs a way to retry.
export default function RecaptchaAlert({ onRetry, disabled }) {
  return (
    <Alert>
      <span className="sg-alert-line">{RECAPTCHA_UNAVAILABLE_MESSAGE}</span>
      <span className="sg-alert-line">
        <LinkBtn disabled={disabled} onClick={onRetry}>
          Try again
        </LinkBtn>
      </span>
    </Alert>
  );
}

RecaptchaAlert.propTypes = {
  disabled: PropTypes.bool,
  onRetry: PropTypes.func.isRequired,
};
