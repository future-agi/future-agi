import React, { useState } from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { Events, trackEvent, PropertyName } from "src/utils/Mixpanel";
import { zodResolver } from "@hookform/resolvers/zod";
import { ForgotPasswordSchema } from "./validation";
import axios, { endpoints } from "src/utils/axios";
import { useMutation } from "@tanstack/react-query";
import { useSnackbar } from "src/components/snackbar";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert,
  BackLink,
  Button,
  Head,
  Ic,
  LinkBtn,
  RHFField,
  Tile,
} from "src/sections/auth/signal/parts";

// ----------------------------------------------------------------------

// Take the path off the link rather than following it: it is built from the
// backend's APP_URL, which need not match the origin serving the app.
const RESET_ROUTE = `${paths.auth.jwt.verify}/`;

const toResetPath = (resetLink) => {
  const start = resetLink?.indexOf(RESET_ROUTE) ?? -1;
  return start === -1 ? null : resetLink.slice(start);
};

export default function ForgotPasswordView() {
  const { enqueueSnackbar } = useSnackbar();
  const navigate = useNavigate();
  const defaultValues = { email: "" };
  const [errorMsg, setErrorMsg] = useState("");
  // Where the link went, once it is sent: the card turns into "Check your email".
  const [sentTo, setSentTo] = useState("");
  // The backend's own wording (it never confirms the account exists).
  const [sentMessage, setSentMessage] = useState("");
  const { isOSS, isSuccess: modeConfirmed } = useDeploymentMode();

  const { handleSubmit, control, reset, getValues } = useForm({
    resolver: zodResolver(ForgotPasswordSchema),
    defaultValues,
  });

  const { mutate: sendPasswordResetLink, isPending: sendingRequest } =
    useMutation({
      mutationFn: (body) =>
        axios.post(`${endpoints.auth.passwordResetInitiate}`, body),
      onSuccess: (data, variable) => {
        const result = data?.data?.result;
        trackEvent(Events.sendPasswordClicked, {
          [PropertyName.email]: variable?.email,
        });
        reset();

        // Never log or track the link: it sets the password on that account.
        const resetPath = toResetPath(result?.reset_link);
        if (resetPath) {
          navigate(resetPath, { state: { email: variable?.email } });
          return;
        }
        const resend = !!sentTo;
        setSentTo(variable?.email || "");
        setSentMessage(result?.message || "");
        // The card says it the first time; a resend leaves the card as it
        // is, so the toast confirms it.
        if (resend) {
          enqueueSnackbar(
            result?.message || "Password reset link is sent to your email",
            { variant: "success" },
          );
        }
      },
      meta: { errorHandled: true },
      onError: (error, variable) => {
        setErrorMsg(
          typeof error?.result === "string"
            ? error?.result
            : "An unexpected error occurred.",
        );
        // On a resend the form is already cleared, so use the sent address.
        const email = variable?.email || getValues("email");
        trackEvent(Events.resetPasswordRequest, {
          [PropertyName.email]: email,
          [PropertyName.status]: false,
        });
      },
    });

  const requestLink = (data) => {
    trackEvent(Events.resetPasswordRequest, {
      [PropertyName.email]: data.email,
      [PropertyName.status]: false,
    });
    setErrorMsg("");
    sendPasswordResetLink(data);
  };
  const onSubmit = handleSubmit(async (data) => requestLink(data));

  const backToLogin = () => navigate(paths.auth.jwt.login);
  const notConfigured = /not configured/i.test(errorMsg);

  if (sentTo) {
    return (
      <AuthSignalLayout mode="login" stepKey="sent">
        <Tile>{Ic.mail(20)}</Tile>
        <Head
          title="Check your email"
          sub={
            sentMessage || (
              <>
                If an account exists for <b className="sg-em">{sentTo}</b>, we
                sent it a reset link.
              </>
            )
          }
        />
        {errorMsg && <Alert kind="bad">{errorMsg}</Alert>}
        <Button variant="secondary" onClick={backToLogin}>
          Back to log in
        </Button>
        <div className="sg-row">
          <span className="sg-muted">
            Didn&apos;t get it?{" "}
            <LinkBtn
              disabled={sendingRequest}
              onClick={() => requestLink({ email: sentTo })}
            >
              {sendingRequest && <span className="sg-mini" />}
              Resend link
            </LinkBtn>
          </span>
        </div>
      </AuthSignalLayout>
    );
  }

  return (
    <AuthSignalLayout mode="login" stepKey="form">
      <form
        onSubmit={onSubmit}
        className="sg-body"
        style={{ animation: "none" }}
      >
        <BackLink to={paths.auth.jwt.login}>Back to log in</BackLink>
        <Tile>{Ic.lock(20)}</Tile>
        <Head
          title="Forgot password?"
          sub="Enter the email address associated with your account. We will email you a link to reset your password."
        />
        <RHFField
          control={control}
          name="email"
          label={modeConfirmed && isOSS ? "Email" : "Work email"}
          placeholder="jane@acme.com"
          autoComplete="email"
          autoFocus
        />
        {!!errorMsg && (
          <Alert kind={notConfigured ? "info" : "bad"}>
            <InlineMessage text={errorMsg} />
          </Alert>
        )}
        <Button type="submit" busy={sendingRequest} busyLabel="Sending">
          Send reset link
        </Button>
      </form>
    </AuthSignalLayout>
  );
}

// Backticks in a server message render as inline code.
function InlineMessage({ text }) {
  return String(text)
    .split("`")
    .map((part, i) =>
      i % 2 ? (
        <code key={i} className="sg-codei">
          {part}
        </code>
      ) : (
        <React.Fragment key={i}>{part}</React.Fragment>
      ),
    );
}

InlineMessage.propTypes = { text: PropTypes.string };
