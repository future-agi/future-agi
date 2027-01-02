import { Typography } from "@mui/material";
import { QueryClientContext } from "@tanstack/react-query";
import React, { useContext, useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { ShowComponent } from "src/components/show";
import { HOST_API } from "src/config-global";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

// The support session's token for this tab, kept across a reload.
const SS_KEY_SOS_ACCESS_TOKEN = "fiSosAccessToken";

const SOS_REDEEM_PATH = "/accounts/sos/redeem/";

// What a refusal means to the operator; the API answers with an empty body.
const REFUSAL_MESSAGES = {
  403: "This link opens only for the person who created it, in a browser signed in to the admin as them.",
  410: "This link has expired or was already used. Create a new one in the admin.",
};
const FAILED_MESSAGE = "Could not start the support session. Try a new link.";
const NO_CODE_MESSAGE = "This page needs an SOS link from the admin.";

// The link's one-time code is redeemed by the operator who created it: the
// API checks their admin session (sent as a cookie) or, failing that, their
// own sign-in to this app. It answers with a support session's access token;
// there is no refresh token, and the session ends after an hour.
async function redeemSosCode(code) {
  const body = new URLSearchParams({ code });
  const ownToken = localStorage.getItem("accessToken");
  if (ownToken && localStorage.getItem("sosMode") !== "true") {
    body.set("operator_token", ownToken);
  }
  const response = await fetch(`${HOST_API}${SOS_REDEEM_PATH}`, {
    method: "POST",
    credentials: "include",
    body,
  });
  if (!response.ok) {
    return { error: REFUSAL_MESSAGES[response.status] || FAILED_MESSAGE };
  }
  const { access } = await response.json();
  return access ? { access } : { error: FAILED_MESSAGE };
}

const SOSLoginPage = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  // The code is read once: it is taken out of the address straight away.
  const codeRef = useRef(searchParams.get("code"));
  const startedRef = useRef(false);
  const [error, setError] = useState(codeRef.current ? null : NO_CODE_MESSAGE);
  const navigate = useNavigate();
  const initialize = useContext(AuthContext)?.initialize;
  const queryClient = useContext(QueryClientContext);

  useEffect(() => {
    // Keep no one-time value in the address, history or a later referrer.
    if (["code", "access", "refresh"].some((name) => searchParams.has(name))) {
      setSearchParams({}, { replace: true });
    }
  }, [searchParams, setSearchParams]);

  useEffect(() => {
    const code = codeRef.current;
    // A code works once: never post it twice, also when effects run twice.
    if (!code || startedRef.current) {
      return;
    }
    startedRef.current = true;

    redeemSosCode(code)
      .catch(() => ({ error: FAILED_MESSAGE }))
      .then((result) => {
        if (!result.access) {
          setError(result.error);
          return;
        }
        localStorage.setItem("sosMode", "true");
        localStorage.setItem("accessToken", result.access);
        // A support session has no refresh token; drop any earlier one.
        localStorage.removeItem("refreshToken");
        sessionStorage.setItem(SS_KEY_SOS_ACCESS_TOKEN, result.access);
        // The support session's account is not known here. Any account id the
        // tab kept belongs to an earlier sign-in, and socket offers name it, so
        // forget it: sockets wait until the tab knows its account again.
        sessionStorage.removeItem(SS_KEY_USER_ID);
        queryClient?.clear();
        // Read the support session now. The tab then shows its account and
        // stores its id, and the waiting sockets open with it, also in a tab
        // that was already signed in (the auth guard re-reads only a
        // signed-out tab). Go on once it is read: the new signed-in state
        // mounts this page anew, so nothing here may wait on this instance.
        Promise.resolve(initialize?.())
          .catch(() => {})
          .then(() => navigate("/dashboard/develop", { replace: true }));
      });
  }, [navigate, initialize, queryClient]);

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        height: "100vh",
      }}
    >
      <h2>🚨 SOS Mode Activating...</h2>
      <p>Setting up emergency access...</p>
      <div
        style={{
          marginTop: "20px",
          padding: "10px",
          backgroundColor: "var(--bg-default)",
          borderRadius: "5px",
          fontSize: "11px",
        }}
      >
        <ShowComponent condition={Boolean(error)}>
          <Typography typography="m2">{error}</Typography>
        </ShowComponent>
        <ShowComponent condition={!error}>
          <Typography typography="s1">
            Page will refresh automatically...
          </Typography>
        </ShowComponent>
      </div>
    </div>
  );
};

export default SOSLoginPage;
