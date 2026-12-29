import React, { useCallback, useEffect, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { useAuthContext } from "src/auth/hooks";
import {
  TOO_MANY_REQUESTS_TITLE,
  tooManyRequestsText,
} from "src/auth/startup-wait";
import { useSnackbar } from "src/components/snackbar";
import { useParams } from "src/routes/hooks";
import { paths } from "src/routes/paths";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert,
  Button,
  Head,
  Ic,
  LinkBtn,
  Tile,
  Wait,
} from "src/sections/auth/signal/parts";
import axiosInstance, { endpoints } from "src/utils/axios";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";

const DEFAULT_INVALID_MESSAGE = "Invitation link is invalid or has expired.";
const DEFAULT_MISMATCH_MESSAGE =
  "You are logged in as a different user. Please logout first to use this invitation link.";
const DEFAULT_FORBIDDEN_MESSAGE =
  "Support sessions cannot accept organization invitations.";

const extractErrorMessage = (error, fallback) => {
  if (typeof error?.error === "string" && error.error.trim()) {
    return error.error;
  }
  if (typeof error?.result === "string" && error.result.trim()) {
    return error.result;
  }
  if (typeof error?.message === "string" && error.message.trim()) {
    return error.message;
  }
  return fallback;
};

export default function InviteAcceptExistingPage() {
  const { token } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const { enqueueSnackbar } = useSnackbar();
  const {
    authenticated,
    loading: authLoading,
    startupWait,
    logout,
  } = useAuthContext();

  const [status, setStatus] = useState("loading");
  const [invite, setInvite] = useState(null);
  const [errorMsg, setErrorMsg] = useState("");
  const [leaving, setLeaving] = useState(false);
  const submittingRef = useRef(false);
  const acceptedRef = useRef(false);

  const loginRedirectUrl = `${paths.auth.jwt.login}?returnTo=${encodeURIComponent(
    location.pathname,
  )}`;

  const classifyError = useCallback(
    (error) => {
      const code = error?.code;
      const statusCode = error?.statusCode ?? error?.response?.status;

      if (statusCode === 401) {
        setStatus("redirecting");
        navigate(loginRedirectUrl, { replace: true });
        return;
      }

      if (code === "authenticated_user_mismatch") {
        setStatus("wrong_user");
        setErrorMsg(extractErrorMessage(error, DEFAULT_MISMATCH_MESSAGE));
        return;
      }

      if (statusCode === 403) {
        setStatus("forbidden");
        setErrorMsg(extractErrorMessage(error, DEFAULT_FORBIDDEN_MESSAGE));
        return;
      }

      setStatus("invalid");
      setErrorMsg(extractErrorMessage(error, DEFAULT_INVALID_MESSAGE));
    },
    [loginRedirectUrl, navigate],
  );

  useEffect(() => {
    submittingRef.current = false;
    acceptedRef.current = false;

    if (authLoading) {
      setStatus("loading");
      return undefined;
    }

    if (!authenticated) {
      setStatus("redirecting");
      navigate(loginRedirectUrl, { replace: true });
      return undefined;
    }

    const trimmedToken = typeof token === "string" ? token.trim() : "";
    if (!trimmedToken) {
      setStatus("invalid");
      setErrorMsg(DEFAULT_INVALID_MESSAGE);
      return undefined;
    }

    const controller = new AbortController();
    let cancelled = false;

    const loadPreview = async () => {
      setStatus("loading");
      setErrorMsg("");
      try {
        const response = await axiosInstance.get(
          endpoints.invite.accept_existing_invitation,
          {
            params: { token: trimmedToken },
            signal: controller.signal,
          },
        );
        if (cancelled) return;
        const data = response?.data;
        if (!data?.valid) {
          setStatus("invalid");
          setErrorMsg(DEFAULT_INVALID_MESSAGE);
          return;
        }
        setInvite(data);
        setStatus("preview");
      } catch (error) {
        if (cancelled || controller.signal.aborted) return;
        classifyError(error);
      }
    };

    loadPreview();

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [
    authLoading,
    authenticated,
    classifyError,
    loginRedirectUrl,
    navigate,
    token,
  ]);

  const { mutate: acceptInvite, isPending } = useMutation({
    mutationFn: () =>
      axiosInstance.post(endpoints.invite.accept_existing_invitation, {
        token: typeof token === "string" ? token.trim() : "",
      }),
    meta: { errorHandled: true },
    onSuccess: (response) => {
      acceptedRef.current = true;
      submittingRef.current = false;
      const data = response?.data;
      const orgName = data?.org_name || invite?.org_name || "the organization";
      setInvite((prev) => ({
        ...prev,
        ...data,
        org_name: orgName,
      }));
      setStatus("accepted");
      enqueueSnackbar(`Joined ${orgName}`, { variant: "success" });
    },
    onError: (error) => {
      submittingRef.current = false;
      if (acceptedRef.current) return;
      classifyError(error);
    },
    onSettled: () => {
      submittingRef.current = false;
    },
  });

  const handleAcceptInvite = useCallback(() => {
    if (submittingRef.current || acceptedRef.current || isPending) return;
    submittingRef.current = true;
    acceptInvite();
  }, [acceptInvite, isPending]);

  const handleLogoutAndRetry = async () => {
    try {
      await logout();
      navigate(loginRedirectUrl, { replace: true });
    } catch {
      window.location.href = loginRedirectUrl;
    }
  };

  const handleGoToDashboard = () => {
    setLeaving(true);
    window.location.replace(paths.dashboard.root);
  };

  const orgName = invite?.org_name || "this organization";
  const invitedBy = invite?.invited_by || "";
  const inviteEmail = invite?.email || "";

  const renderContent = () => {
    // The start-up read waits after a 429 (src/auth/startup-wait.js).
    if (authLoading && startupWait) {
      return (
        <Wait
          title={TOO_MANY_REQUESTS_TITLE}
          sub={tooManyRequestsText(startupWait)}
        />
      );
    }

    if (status === "loading") {
      return (
        <Wait
          title="Loading invitation"
          sub={
            authLoading
              ? "Checking your session…"
              : "Validating the invite link…"
          }
        />
      );
    }

    if (status === "redirecting") {
      return (
        <Wait title="Sign in required" sub="Redirecting you to sign in…" />
      );
    }

    if (status === "wrong_user") {
      return (
        <>
          <Tile>{Ic.users(20)}</Tile>
          <Head title="Wrong account" />
          {errorMsg && <Alert kind="warn">{errorMsg}</Alert>}
          <Button onClick={handleLogoutAndRetry}>
            Log out &amp; try again
          </Button>
          <div className="sg-row">
            <LinkBtn to={paths.dashboard.root}>Back to dashboard</LinkBtn>
          </div>
        </>
      );
    }

    if (status === "forbidden") {
      return (
        <>
          <Tile>{Ic.shield(20)}</Tile>
          <Head title="Action not available" />
          {errorMsg && <Alert kind="warn">{errorMsg}</Alert>}
          <div className="sg-row">
            <LinkBtn to={paths.dashboard.root}>Back to dashboard</LinkBtn>
          </div>
        </>
      );
    }

    if (status === "invalid") {
      return (
        <>
          <Tile>{Ic.clock(20)}</Tile>
          <Head
            title="Invite link unavailable"
            sub={errorMsg || DEFAULT_INVALID_MESSAGE}
          />
          <div className="sg-row">
            <LinkBtn to={paths.dashboard.root}>Back to dashboard</LinkBtn>
          </div>
        </>
      );
    }

    if (status === "accepted") {
      return (
        <>
          <Tile>{Ic.ok(20)}</Tile>
          <Head
            title={`You joined ${orgName}`}
            sub="Your organization access is now active."
          />
          <Button
            onClick={handleGoToDashboard}
            busy={leaving}
            busyLabel="Opening dashboard"
          >
            Go to dashboard
          </Button>
        </>
      );
    }

    return (
      <div className="sg-body" style={{ animation: "none" }}>
        <div className="sg-org">
          <span className="sg-av">{orgName.charAt(0).toUpperCase()}</span>
          <div>
            <b>{orgName}</b>
            <span>
              {invitedBy ? `${invitedBy} invited you` : "You’re invited"}
            </span>
          </div>
        </div>
        <Head
          title={`Join ${orgName}`}
          sub={
            inviteEmail
              ? `Accept this invitation to join ${orgName} as ${inviteEmail}.`
              : `Accept this invitation to join ${orgName}.`
          }
        />
        {!!errorMsg && <Alert>{errorMsg}</Alert>}
        <Button
          onClick={handleAcceptInvite}
          busy={isPending}
          busyLabel="Accepting invitation"
        >
          Accept invitation
        </Button>
        <div className="sg-row">
          <LinkBtn to={paths.dashboard.root}>Back to dashboard</LinkBtn>
        </div>
      </div>
    );
  };

  return (
    <div className={AUTH_REPLAY_MASK_CLASS} style={{ display: "contents" }}>
      <AuthSignalLayout mode="signup" stepKey={status}>
        {renderContent()}
      </AuthSignalLayout>
    </div>
  );
}
