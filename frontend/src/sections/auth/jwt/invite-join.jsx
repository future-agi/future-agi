import React, { useEffect, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import axiosInstance, { endpoints } from "src/utils/axios";
import { useParams } from "src/routes/hooks";
import { paths } from "src/routes/paths";
import { useAuthContext } from "src/auth/hooks";
import { useOrganization } from "src/contexts/OrganizationContext";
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
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";

// The invite email to an account that already exists links here. Opening it
// signed in to that account shows what the invite offers; joining is a
// separate, explicit step.
//
// The server gives one answer for every link it will not honour (expired,
// cancelled, already used, or sent to another account), so this page does
// not tell those apart, and never shows the address the invite went to.

const TOO_MANY = "Too many attempts. Wait a minute, then try again.";

export default function InviteJoinPage() {
  const { inviteId, token } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const { user, logout } = useAuthContext();
  const { switchOrganization } = useOrganization();

  // "loading" | "ready" | "unavailable" | "retry"
  const [status, setStatus] = useState("loading");
  const [offer, setOffer] = useState(null);
  const [errorMsg, setErrorMsg] = useState("");
  const [leaving, setLeaving] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    axiosInstance
      .get(endpoints.rbac.inviteJoin(inviteId, token))
      .then((response) => {
        if (cancelled) return;
        setOffer(response?.data?.result || null);
        setStatus("ready");
      })
      .catch((error) => {
        if (cancelled) return;
        // Only the server's refusal means the link can't be used; a limit,
        // a server error or no answer may pass, so the page offers a retry.
        const code = error?.statusCode;
        setStatus(
          code === 429 || !code || code >= 500 ? "retry" : "unavailable",
        );
      });
    return () => {
      cancelled = true;
    };
  }, [inviteId, token, attempt]);

  const { mutate: join, isPending } = useMutation({
    mutationFn: () =>
      axiosInstance.post(endpoints.rbac.inviteJoin(inviteId, token)),
    onSuccess: async (response) => {
      setLeaving(true);
      const organizationId = response?.data?.result?.organization_id;
      try {
        // Reloads into the organization just joined.
        await switchOrganization(organizationId);
      } catch {
        window.location.assign(paths.dashboard.root);
      }
    },
    meta: { errorHandled: true },
    onError: (error) => {
      if (error?.statusCode === 429) {
        setErrorMsg(TOO_MANY);
        return;
      }
      setStatus("unavailable");
    },
  });

  const signInWithAnotherAccount = async () => {
    const returnTo = encodeURIComponent(location.pathname);
    try {
      await logout();
    } finally {
      window.location.assign(`${paths.auth.jwt.login}?returnTo=${returnTo}`);
    }
  };

  const orgName = offer?.organization_name || "";
  const invitedBy = offer?.invited_by || "";
  const role = offer?.org_role || "";

  const renderLoading = (
    <Wait title="Opening your invitation" sub="Checking the invite link…" />
  );

  const renderUnavailable = (
    <>
      <Tile>{Ic.clock(20)}</Tile>
      <Head
        title="This invitation can’t be used"
        sub="It may have expired, been cancelled or already been used, or it was sent to a different account than the one you’re signed in with. A sign-in through another organization’s single sign-on can’t accept it either."
      />
      {user?.email && <Alert kind="info">Signed in as {user.email}</Alert>}
      <Button variant="secondary" onClick={signInWithAnotherAccount}>
        Sign in with another account
      </Button>
      <div className="sg-row">
        <LinkBtn onClick={() => navigate(paths.dashboard.root)}>
          Go to dashboard
        </LinkBtn>
      </div>
    </>
  );

  const renderRetry = (
    <>
      <Tile>{Ic.clock(20)}</Tile>
      <Head
        title="We couldn’t load this invitation"
        sub="This is usually brief. Try again in a moment."
      />
      <Button
        onClick={() => {
          setStatus("loading");
          setAttempt((count) => count + 1);
        }}
      >
        Try again
      </Button>
      <div className="sg-row">
        <LinkBtn onClick={() => navigate(paths.dashboard.root)}>
          Go to dashboard
        </LinkBtn>
      </div>
    </>
  );

  const renderOffer = (
    <div className="sg-body" style={{ animation: "none" }}>
      {orgName && (
        <div className="sg-org" data-testid="invite-join-org">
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
        title={orgName ? `Join ${orgName}` : "Join organization"}
        sub={
          role
            ? `You’ll join as ${role}. Nothing is shared until you join.`
            : "Nothing is shared until you join."
        }
      />
      {!!errorMsg && <Alert kind="warn">{errorMsg}</Alert>}
      <Button
        onClick={() => {
          setErrorMsg("");
          join();
        }}
        busy={isPending || leaving}
        busyLabel="Joining"
      >
        {orgName ? `Join ${orgName}` : "Join"}
      </Button>
      <div className="sg-row">
        <LinkBtn
          disabled={isPending || leaving}
          onClick={() => navigate(paths.dashboard.root)}
        >
          Not now
        </LinkBtn>
      </div>
    </div>
  );

  const renderContent = () => {
    if (status === "loading") return renderLoading;
    if (status === "unavailable") return renderUnavailable;
    if (status === "retry") return renderRetry;
    return renderOffer;
  };

  return (
    // Session replay masks text inside this root.
    <div className={AUTH_REPLAY_MASK_CLASS} style={{ display: "contents" }}>
      <AuthSignalLayout mode="login" stepKey={status}>
        {renderContent()}
      </AuthSignalLayout>
    </div>
  );
}
