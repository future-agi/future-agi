import React, { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { HOST_API } from "src/config-global";
import { paths } from "src/routes/paths";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import {
  Alert,
  Button,
  Head,
  Ic,
  LinkBtn,
  Tile,
} from "src/sections/auth/signal/parts";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";

// ----------------------------------------------------------------------

const SIGNIN_UNLOCK_REDEEM_PATH = "/accounts/signin-unlock/redeem/";

const BUSY_MESSAGE = "Too many attempts. Please wait a while and try again.";
const RETRY_MESSAGE = "Could not unlock sign-in. Please try again.";

// The link's token is sent in the body, never in an address. It needs no
// session, so none is sent.
const redeemUnlockToken = (token) =>
  fetch(`${HOST_API}${SIGNIN_UNLOCK_REDEEM_PATH}`, {
    method: "POST",
    credentials: "omit",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });

export default function UnlockAccountView() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  // The token is read once: it is taken out of the address straight away.
  const tokenRef = useRef(searchParams.get("token")?.trim() || "");
  const submittingRef = useRef(false);
  const [status, setStatus] = useState(
    tokenRef.current ? "ready" : "unavailable",
  );
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");

  useEffect(() => {
    // Keep no one-time value in the address, history or a later referrer.
    if (searchParams.has("token")) {
      const kept = new URLSearchParams(searchParams);
      kept.delete("token");
      setSearchParams(kept, { replace: true });
    }
  }, [searchParams, setSearchParams]);

  // The link works once, and for the browser that uses it. Opening the page
  // therefore sends nothing; the reader's own click does.
  const unlock = async () => {
    if (submittingRef.current) return;
    submittingRef.current = true;
    setSubmitting(true);
    setErrorMsg("");
    try {
      const response = await redeemUnlockToken(tokenRef.current);
      if (response.ok) {
        setStatus("unlocked");
      } else if (response.status === 400) {
        setStatus("unavailable");
      } else {
        setErrorMsg(response.status === 429 ? BUSY_MESSAGE : RETRY_MESSAGE);
      }
    } catch {
      setErrorMsg(RETRY_MESSAGE);
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  // Replace, so Back does not return to a used link.
  const goToLogin = () => navigate(paths.auth.jwt.login, { replace: true });

  const renderContent = () => {
    if (status === "unlocked") {
      return (
        <>
          <Tile>{Ic.ok(20)}</Tile>
          <Head
            title="Sign-in unlocked"
            sub="Log in from this browser now. One log-in attempt is let through, within the next few minutes."
          />
          <Button onClick={goToLogin}>Continue to log in</Button>
        </>
      );
    }

    if (status === "unavailable") {
      return (
        <>
          <Tile>{Ic.clock(20)}</Tile>
          <Head
            title="Unlock link unavailable"
            sub="This link is invalid, has expired or was already used. If you just unlocked sign-in, log in now. Otherwise, reset your password to get back in."
          />
          <Button onClick={goToLogin}>Go to log in</Button>
          <div className="sg-row">
            <LinkBtn to={paths.auth.jwt["forget-password"]}>
              Reset password
            </LinkBtn>
          </div>
        </>
      );
    }

    return (
      <>
        <Tile>{Ic.lock(20)}</Tile>
        <Head
          title="Unlock sign-in"
          sub="Sign-in to your account is paused after too many failed attempts. Unlock it for this browser, then log in with your password."
        />
        {!!errorMsg && <Alert>{errorMsg}</Alert>}
        <Button onClick={unlock} busy={submitting} busyLabel="Unlocking">
          Unlock sign-in
        </Button>
        <div className="sg-row">
          <LinkBtn to={paths.auth.jwt.login}>Back to log in</LinkBtn>
        </div>
      </>
    );
  };

  return (
    <div className={AUTH_REPLAY_MASK_CLASS} style={{ display: "contents" }}>
      <AuthSignalLayout mode="login" stepKey={status}>
        {renderContent()}
      </AuthSignalLayout>
    </div>
  );
}
