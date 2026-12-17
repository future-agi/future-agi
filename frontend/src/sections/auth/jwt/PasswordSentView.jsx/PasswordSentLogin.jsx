import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React from "react";
import { Field, Head, Ic, LinkBtn, Tile } from "src/sections/auth/signal/parts";
import axios, { endpoints } from "src/utils/axios";
import logger from "src/utils/logger";

const PasswordSentLogin = ({
  email,
  emailLabel = "Email address",
  setRegisterSuccess,
}) => {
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
        message:
          "A link to set your password has been sent to your registered email address.",
        autoHideDuration: 3000,
      });
    },
    onError: (err) => {
      logger.error("Resending the set-password link failed", err);
      enqueueSnackbar({
        variant: "error",
        message: "Could not resend the link. Please try again.",
        autoHideDuration: 3000,
      });
    },
  });

  return (
    <>
      <Tile>{Ic.mail(20)}</Tile>
      <Head
        title="Set your password"
        sub="Open the link we sent to your email to set your password."
      />
      <Field label={emailLabel} value={email} readOnly />
      <div className="sg-row">
        <span className="sg-muted">
          Didn&apos;t receive the link?{" "}
          <LinkBtn
            disabled={isResending}
            onClick={() => !isResending && handleResendPassword(email)}
          >
            {isResending && <span className="sg-mini" />}
            Resend
          </LinkBtn>
        </span>
        <LinkBtn onClick={() => setRegisterSuccess(false)}>
          Back to sign up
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
