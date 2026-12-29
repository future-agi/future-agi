import React from "react";
import PropTypes from "prop-types";
import { Alert, LinkBtn } from "src/sections/auth/signal/parts";
import { useAuthTranslate } from "src/locales/use-locales";

export const RECAPTCHA_UNAVAILABLE_MESSAGE =
  "Verification could not load. Check your connection and any ad or script blocker that may stop reCAPTCHA, then try again.";

// Shown when no reCAPTCHA token could be obtained, or the server refused it.
// The request is never sent without a token, so the user needs a way to retry.
export default function RecaptchaAlert({ onRetry, disabled }) {
  const { t } = useAuthTranslate();

  return (
    <Alert>
      <span className="sg-alert-line">
        {t("auth.recaptchaUnavailable", {
          defaultValue: RECAPTCHA_UNAVAILABLE_MESSAGE,
        })}
      </span>
      <span className="sg-alert-line">
        <LinkBtn disabled={disabled} onClick={onRetry}>
          {t("auth.tryAgain", { defaultValue: "Try again" })}
        </LinkBtn>
      </span>
    </Alert>
  );
}

RecaptchaAlert.propTypes = {
  disabled: PropTypes.bool,
  onRetry: PropTypes.func.isRequired,
};
