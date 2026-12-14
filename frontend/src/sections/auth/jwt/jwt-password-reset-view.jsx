import React, { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { trackEvent, Events, PropertyName } from "src/utils/Mixpanel";
import { paths } from "src/routes/paths";
import { useSnackbar } from "src/components/snackbar";
import { redirectToLoginWithNotice } from "./password-success-notice";
import { zodResolver } from "@hookform/resolvers/zod";
import { ResetPasswordSchema } from "./validation";
import { useMutation } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { useLocation, useNavigate } from "react-router";
import { useParams } from "src/routes/hooks";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert,
  Button,
  Head,
  LinkBtn,
  RHFField,
} from "src/sections/auth/signal/parts";

export default function ResetPasswordView() {
  const [errorMsg, setErrorMsg] = useState("");
  // The backend answers 403 when the link itself is bad (expired, used or
  // not this account) and 400 for password problems, which a new link
  // wouldn't fix.
  const [linkInvalid, setLinkInvalid] = useState(false);
  const { uuid, token } = useParams();
  const navigate = useNavigate();
  const { enqueueSnackbar } = useSnackbar();
  // Known when the reset page was opened straight from Forgot password.
  const resetEmail = useLocation().state?.email;

  const defaultValues = {
    newPassword: "",
    repeatPassword: "",
  };

  const { handleSubmit, control, watch, trigger } = useForm({
    mode: "onChange",
    defaultValues,
    resolver: zodResolver(ResetPasswordSchema),
  });

  const newPassword = watch("newPassword");
  const repeatPassword = watch("repeatPassword");

  const handlePasswordChange = () => {
    trackEvent(Events.passwordChangeEvents, {
      [PropertyName.formFields]: { new_password_entered: true },
    });
  };

  const handleRepeatPasswordChange = () => {
    trackEvent(Events.passwordChangeEvents, {
      [PropertyName.formFields]: { re_entered_new_password_entered: true },
    });
  };

  useEffect(() => {
    if (repeatPassword) {
      trigger("repeatPassword");
    }
  }, [newPassword, trigger, repeatPassword]);

  useEffect(() => {
    if (newPassword && repeatPassword && newPassword === repeatPassword) {
      trackEvent(Events.passwordChangeEvents, {
        [PropertyName.formFields]: { password_match: true },
      });
    }
  }, [newPassword, repeatPassword]);

  // The submit stays busy while the page leaves for login.
  const [leaving, setLeaving] = useState(false);
  const { mutate: setNewPassword, isPending } = useMutation({
    mutationFn: (body) =>
      axios.post(endpoints.auth.passwordReset(uuid, token), body),
    onSuccess: () => {
      trackEvent(Events.passwordChangeEvents, {
        [PropertyName.formFields]: {
          new_password_entered: true,
          re_entered_new_password_entered: true,
          password_match: true,
          updateClicked: true,
        },
      });
      // A full page load to log in, so the used link leaves history and the
      // login page shows the notice.
      setLeaving(true);
      redirectToLoginWithNotice("reset", enqueueSnackbar, navigate);
    },
    meta: { errorHandled: true },
    onError: (error) => {
      const badLink = error?.statusCode === 403;
      setLinkInvalid(badLink);
      setErrorMsg(
        badLink
          ? // The backend says "Token has expired." for used, expired and
            // mismatched links alike.
            "This reset link is no longer valid."
          : typeof error?.result === "string"
            ? error?.result
            : "An unexpected error occurred.",
      );
    },
  });

  const onSubmit = handleSubmit(async (data) => {
    setErrorMsg("");
    setLinkInvalid(false);
    setNewPassword({
      new_password: data.newPassword,
      repeat_password: data.repeatPassword,
    });
    trackEvent(Events.passwordChangeEvents, {
      [PropertyName.formFields]: { updateClicked: true },
    });
  });

  return (
    <AuthSignalLayout mode="login" stepKey="reset">
      <form
        onSubmit={onSubmit}
        className="sg-body"
        style={{ animation: "none" }}
      >
        <Head
          title="Reset password"
          sub={resetEmail ? `For ${resetEmail}` : undefined}
        />
        <RHFField
          control={control}
          name="newPassword"
          label="Password"
          placeholder="Enter your password"
          autoComplete="new-password"
          autoFocus
          eye
          help="At least 8 characters, with a letter and a number or symbol."
          onChange={handlePasswordChange}
        />
        <RHFField
          control={control}
          name="repeatPassword"
          label="Confirm password"
          placeholder="Confirm your password"
          autoComplete="new-password"
          eye
          onChange={handleRepeatPasswordChange}
        />
        {!!errorMsg && <Alert>{errorMsg}</Alert>}
        <Button
          type="submit"
          busy={isPending || leaving}
          busyLabel="Updating password"
        >
          Update password
        </Button>
        <div className="sg-row">
          {linkInvalid ? (
            <LinkBtn to={paths.auth.jwt["forget-password"]}>
              Request a new link
            </LinkBtn>
          ) : (
            <LinkBtn to={paths.auth.jwt.login}>Back to log in</LinkBtn>
          )}
        </div>
      </form>
    </AuthSignalLayout>
  );
}
