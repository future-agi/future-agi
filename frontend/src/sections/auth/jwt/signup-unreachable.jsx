import React from "react";
import PropTypes from "prop-types";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import { Alert, Button, Head } from "src/sections/auth/signal/parts";
import { useAuthTranslate } from "src/locales/use-locales";

// The sign-up address while the server does not say what it is: a cloud, a new
// install or one that has its owner. The form differs for each, so none is shown.
export default function SignupUnreachable({ busy = false, onRetry }) {
  const { t } = useAuthTranslate();

  return (
    <AuthSignalLayout mode="signup" showLanguageSwitcher>
      <Head
        title={t("auth.registerTitle", { defaultValue: "Create your account" })}
      />
      <Alert>
        {t("auth.signupNetworkError", {
          defaultValue:
            "Unable to reach the server. Check your connection and try again.",
        })}
      </Alert>
      <Button onClick={onRetry} busy={busy}>
        {t("auth.tryAgain", { defaultValue: "Try again" })}
      </Button>
    </AuthSignalLayout>
  );
}

SignupUnreachable.propTypes = {
  busy: PropTypes.bool,
  onRetry: PropTypes.func.isRequired,
};
