import React, { useEffect, useState } from "react";
import { markAuthMethodPending } from "src/auth/last-auth-method";
import { useForm } from "react-hook-form";
import { paths } from "src/routes/paths";
import { zodResolver } from "@hookform/resolvers/zod";
import { ResetPasswordSchema } from "./validation";
import { useMutation } from "@tanstack/react-query";
import axiosInstance, { endpoints } from "src/utils/axios";
import { useSnackbar } from "src/components/snackbar";
import { useNavigate, useLocation } from "react-router-dom";
import { useParams } from "src/routes/hooks";
import { useAuthContext } from "src/auth/hooks";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert,
  Button,
  Field,
  Head,
  Ic,
  LinkBtn,
  RHFField,
  Tile,
  Wait,
} from "src/sections/auth/signal/parts";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import { redirectToLoginWithNotice } from "./password-success-notice";

export default function InviteAcceptedPage() {
  const [errorMsg, setErrorMsg] = useState("");
  const [tokenStatus, setTokenStatus] = useState("loading"); // "loading" | "valid" | "invalid" | "wrong_user"
  const { enqueueSnackbar } = useSnackbar();
  const { uuid, token } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const { login, logout } = useAuthContext();

  const orgName = location.state?.orgName || "";
  // Passed on from the accept step when the invite carries them.
  const inviteEmail = location.state?.email || "";
  const invitedBy = location.state?.invitedBy || "";

  // Validate invite token on mount
  useEffect(() => {
    let cancelled = false;

    const validateToken = async () => {
      try {
        await axiosInstance.get(
          endpoints.invite.accept_invitation(uuid, token),
        );
        if (!cancelled) {
          setTokenStatus("valid");
        }
      } catch (error) {
        if (!cancelled) {
          // Check if this is a "wrong user" error
          if (error?.code === "authenticated_user_mismatch") {
            setTokenStatus("wrong_user");
            setErrorMsg(
              error?.error ||
                "You are logged in as a different user. Please logout first.",
            );
          } else {
            setTokenStatus("invalid");
          }
        }
      }
    };

    validateToken();

    return () => {
      cancelled = true;
    };
  }, [uuid, token]);

  const defaultValues = {
    newPassword: "",
    repeatPassword: "",
  };

  const { handleSubmit, control, watch, trigger } = useForm({
    mode: "onChange",
    defaultValues,
    resolver: zodResolver(ResetPasswordSchema),
  });

  // The submit stays busy while the page leaves, so a used link cannot be
  // submitted a second time.
  const [leaving, setLeaving] = useState(false);
  const { mutate: setNewPassword, isPending } = useMutation({
    mutationFn: (body) =>
      axiosInstance.post(endpoints.invite.accept_invitation(uuid, token), {
        new_password: body.newPassword,
        repeat_password: body.repeatPassword,
      }),
    onSuccess: async (response) => {
      setLeaving(true);
      try {
        markAuthMethodPending("email");
        await login(response);
        window.location.replace(
          response?.data?.is_first_login
            ? paths.auth.jwt.setup_org
            : paths.dashboard.root,
        );
      } catch {
        redirectToLoginWithNotice("invite", enqueueSnackbar, navigate);
      }
    },
    meta: { errorHandled: true },
    onError: (error) => {
      setErrorMsg(
        typeof error?.result === "string"
          ? error.result
          : error?.error || "An unexpected error occurred.",
      );
    },
  });

  const onSubmit = handleSubmit(async (data) => {
    setErrorMsg("");
    setNewPassword(data);
  });

  const renderForm = (
    <form onSubmit={onSubmit} className="sg-body" style={{ animation: "none" }}>
      {orgName && (
        <div className="sg-org">
          <span className="sg-av">{orgName.charAt(0).toUpperCase()}</span>
          <div>
            <b>{orgName}</b>
            <span>
              {invitedBy ? `${invitedBy} invited you` : "You’re invited"}
            </span>
          </div>
        </div>
      )}
      <Head
        title="Set your password"
        sub={
          orgName
            ? `Welcome to ${orgName}! Set a password to get started.`
            : "Set a password to get started."
        }
      />
      {inviteEmail && (
        <Field label="Email address" value={inviteEmail} readOnly />
      )}
      <RHFField
        control={control}
        name="newPassword"
        label="Password"
        placeholder="Enter your password"
        autoComplete="new-password"
        autoFocus
        eye
        help="At least 8 characters, with a letter and a number or symbol."
        onChange={() => {
          if (watch("repeatPassword")) trigger("repeatPassword");
        }}
      />
      <RHFField
        control={control}
        name="repeatPassword"
        label="Confirm password"
        placeholder="Confirm your password"
        autoComplete="new-password"
        eye
      />
      {!!errorMsg && <Alert>{errorMsg}</Alert>}
      <Button
        type="submit"
        busy={isPending || leaving}
        busyLabel="Setting password"
      >
        Set password &amp; continue
      </Button>
    </form>
  );

  const renderTokenInvalid = (
    <>
      <Tile>{Ic.clock(20)}</Tile>
      <Head
        title="Invite link expired"
        sub="This invite link has expired or is invalid. Contact your administrator for a new invite."
      />
      <Button
        variant="secondary"
        onClick={() => navigate(paths.auth.jwt["forget-password"])}
      >
        Go to forgot password
      </Button>
      <div className="sg-row">
        <LinkBtn to={paths.auth.jwt.login}>Back to log in</LinkBtn>
      </div>
    </>
  );

  const renderLoading = (
    <Wait title="Accepting your invitation" sub="Validating the invite link…" />
  );

  const handleLogoutAndRetry = async () => {
    try {
      await logout();
      // After logout, reload the page to retry the invitation
      window.location.reload();
    } catch {
      // If logout fails, just redirect to login
      window.location.href = "/auth/jwt/login";
    }
  };

  const renderWrongUser = (
    <>
      <Tile>{Ic.users(20)}</Tile>
      <Head title="Wrong account" />
      {errorMsg && <Alert kind="warn">{errorMsg}</Alert>}
      <Button onClick={handleLogoutAndRetry}>Log out &amp; try again</Button>
    </>
  );

  const renderPageContent = () => {
    if (tokenStatus === "loading") return renderLoading;
    if (tokenStatus === "invalid") return renderTokenInvalid;
    if (tokenStatus === "wrong_user") return renderWrongUser;
    return renderForm;
  };

  return (
    // Session replay masks text and input values inside this root.
    <div className={AUTH_REPLAY_MASK_CLASS} style={{ display: "contents" }}>
      <AuthSignalLayout mode="signup" stepKey={tokenStatus}>
        {renderPageContent()}
      </AuthSignalLayout>
    </div>
  );
}
