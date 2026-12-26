import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React from "react";
import { useAuthTranslate } from "src/locales/use-locales";
import { Field, Head, Ic, LinkBtn, Tile } from "src/sections/auth/signal/parts";
import axios, { endpoints } from "src/utils/axios";
import logger from "src/utils/logger";

const PasswordSentLogin = ({ email, emailLabel, setRegisterSuccess }) => {
  const { t } = useAuthTranslate();
  const resolvedEmailLabel =
    emailLabel ?? t("auth.emailLabel", { defaultValue: "Email address" });

  const { mutate: handleResendPassword, isPending: isResending } = useMutation({
    mutationFn: (email) =>
      axios.post(endpoints.auth.passwordResetInitiate, {
        email,
      }),
    meta: {
      errorHandled: true,
    },
    onSuccess: () => {
      enqueueSnackbar({
        variant: "success",
        message: t("auth.passwordLinkSentSuccess", {
          defaultValue:
            "A link to set your password has been sent to your registered email address.",
        }),
        autoHideDuration: 3000,
      });
    },
    onError: (err) => {
      logger.error("Resending the set-password link failed", err);
      enqueueSnackbar({
        variant: "error",
        message: t("auth.passwordLinkSentError", {
          defaultValue: "Could not resend the link. Please try again.",
        }),
        autoHideDuration: 3000,
      });
    },
  });

  return (
    <>
      <Tile>{Ic.mail(20)}</Tile>
      <Head
        title={t("auth.passwordSentTitle", {
          defaultValue: "Set your password",
        })}
        sub={t("auth.passwordSentSub", {
          defaultValue:
            "Open the link we sent to your email to set your password.",
        })}
      />
      <Field label={resolvedEmailLabel} value={email} readOnly />
      <div className="sg-row">
        <span className="sg-muted">
          {t("auth.didntReceiveLink", {
            defaultValue: "Didn't receive the link?",
          })}{" "}
          <LinkBtn
            disabled={isResending}
            onClick={() => !isResending && handleResendPassword(email)}
          >
            {isResending && <span className="sg-mini" />}
            {t("auth.resend", { defaultValue: "Resend" })}
          </LinkBtn>
        </span>
        <LinkBtn onClick={() => setRegisterSuccess(false)}>
          {t("auth.backToSignUp", { defaultValue: "Back to sign up" })}
        </LinkBtn>
      </div>
    </>
  );
};

export default PasswordSentLogin;

PasswordSentLogin.propTypes = {
  email: PropTypes.string.isRequired,
  emailLabel: PropTypes.string,
  setRegisterSuccess: PropTypes.func,
};
