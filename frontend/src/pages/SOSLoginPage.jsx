import { Typography } from "@mui/material";
import React, { useContext, useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { ShowComponent } from "src/components/show";
import { HOST_API } from "src/config-global";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

const SOSLoginPage = () => {
  const [searchParams] = useSearchParams();
  const code = searchParams.get("code");
  const navigate = useNavigate();
  const refreshTimeoutRef = useRef(null);
  const redeemedRef = useRef(false);
  const mountedRef = useRef(false);
  const initialize = useContext(AuthContext)?.initialize;
  const initializeRef = useRef(initialize);
  const [errorMessage, setErrorMessage] = useState("");
  const [ready, setReady] = useState(false);

  useEffect(() => {
    initializeRef.current = initialize;
  }, [initialize]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (refreshTimeoutRef.current) {
        clearTimeout(refreshTimeoutRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (!code) {
      setErrorMessage("Missing SOS handoff code.");
      return;
    }
    // One redeem per visit, including an effect replay: the code works once.
    if (redeemedRef.current) {
      return;
    }
    redeemedRef.current = true;

    const redeemHandoff = async () => {
      try {
        const endpoint = `${(HOST_API || "").replace(/\/$/, "")}/accounts/handoff/redeem/`;
        const response = await fetch(endpoint, {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ code, kind: "sos" }),
        });
        if (!response.ok) {
          throw new Error("SOS handoff code was rejected or expired.");
        }
        const data = await response.json();
        if (!data?.access) {
          throw new Error("Did not receive an SOS access token.");
        }
        if (!mountedRef.current) return;

        localStorage.setItem("sosMode", "true");
        localStorage.setItem("accessToken", data.access);
        // A support session never renews, so it keeps no refresh token.
        localStorage.removeItem("refreshToken");
        if (typeof window !== "undefined" && window.history?.replaceState) {
          window.history.replaceState({}, "", "/sos");
        }
        // The support session's account is not known here. Any account id the
        // tab kept belongs to an earlier sign-in, and socket offers name it, so
        // forget it: sockets wait until the tab knows its account again.
        sessionStorage.removeItem(SS_KEY_USER_ID);
        // Read the support session now. The tab then shows its account and
        // stores its id, and the waiting sockets open with it, also in a tab that
        // was already signed in (the auth guard re-reads only a signed-out tab).
        initializeRef.current?.();
        setReady(true);

        refreshTimeoutRef.current = setTimeout(() => {
          navigate("/dashboard/develop");
        }, 1000); // Small delay to show the loading message
      } catch (err) {
        if (mountedRef.current) {
          setErrorMessage(err?.message || "Could not redeem SOS handoff code.");
        }
      }
    };

    redeemHandoff();
  }, [code, navigate]);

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
      <h2>SOS Mode Activating...</h2>
      <p>Setting up emergency access...</p>
      <div
        style={{
          marginTop: "20px",
          padding: "10px",
          backgroundColor: "var(--bg-default)",
          borderRadius: "5px",
          fontSize: "12px",
        }}
      >
        <ShowComponent condition={Boolean(errorMessage)}>
          <Typography typography="m2">{errorMessage}</Typography>
        </ShowComponent>
        <ShowComponent condition={Boolean(ready && !errorMessage)}>
          <Typography typography="s1">
            Page will refresh automatically...
          </Typography>
        </ShowComponent>
      </div>
    </div>
  );
};

export default SOSLoginPage;
