import { useMutation } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React from "react";
import {
  Button,
  Field,
  Head,
  Ic,
  LinkBtn,
  RHFField,
  Tile,
} from "src/sections/auth/signal/parts";
import axios, { endpoints } from "src/utils/axios";
import logger from "src/utils/logger";

const PasswordSentLogin = ({
  email,
  emailLabel = "Email address",
  setRegisterSuccess,
  errorMsg,
  isSubmitting,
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
          "Your password has been sent to your registered email address.",
        autoHideDuration: 3000,
      });
    },
    onError: (err) => {
      logger.error("Resending the sign-up password failed", err);
      enqueueSnackbar({
        variant: "error",
        message:
          "We couldn't resend your password, so wait a minute and select Resend again.",
        autoHideDuration: 3000,
      });
    },
  });

  return (
    <>
      <Tile>{Ic.mail(20)}</Tile>
      <Head title="We sent you a password" sub="Check your email." />
      <Field label={emailLabel} value={email} readOnly />
      <RHFField
        name="password"
        label="Password"
        placeholder="Enter password"
        autoComplete="current-password"
        autoFocus
        eye
        error={errorMsg ? "Please recheck the password." : undefined}
      />
      <Button type="submit" busy={isSubmitting} busyLabel="Continuing">
        Continue
      </Button>
      <div className="sg-row">
        <span className="sg-muted">
          Didn&apos;t receive your password?{" "}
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
  errorMsg: PropTypes.string,
  isSubmitting: PropTypes.bool,
};
