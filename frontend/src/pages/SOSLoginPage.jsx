import { Typography } from "@mui/material";
import React, { useContext, useEffect, useRef } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { ShowComponent } from "src/components/show";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

const SOSLoginPage = () => {
  const [searchParams] = useSearchParams();

  const access = searchParams.get("access");
  const refresh = searchParams.get("refresh");
  const navigate = useNavigate();
  const refreshTimeoutRef = useRef(null);
  const initialize = useContext(AuthContext)?.initialize;

  useEffect(() => {
    if (!access || !refresh) {
      return;
    }
    // Set items in localStorage when user visits this route
    localStorage.setItem("sosMode", "true");
    localStorage.setItem("accessToken", access);
    localStorage.setItem("refreshToken", refresh);
    // The support session's account is not known here. Any account id the
    // tab kept belongs to an earlier sign-in, and socket offers name it, so
    // forget it: sockets wait until the tab knows its account again.
    sessionStorage.removeItem(SS_KEY_USER_ID);
    // Read the support session now. The tab then shows its account and
    // stores its id, and the waiting sockets open with it, also in a tab that
    // was already signed in (the auth guard re-reads only a signed-out tab).
    initialize?.();

    // Refresh the page after setting localStorage
    refreshTimeoutRef.current = setTimeout(() => {
      navigate("/dashboard/develop");
    }, 1000); // Small delay to show the loading message

    return () => {
      if (refreshTimeoutRef.current) {
        clearTimeout(refreshTimeoutRef.current);
      }
    };
  }, [access, refresh, navigate, initialize]);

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
          fontSize: "12px",
        }}
      >
        <ShowComponent condition={Boolean(!access || !refresh)}>
          <Typography typography="m2">
            Did not receive access token or refresh token
          </Typography>
        </ShowComponent>
        <ShowComponent condition={Boolean(access && refresh)}>
          <Typography typography="s1">
            Page will refresh automatically...
          </Typography>
        </ShowComponent>
      </div>
    </div>
  );
};

export default SOSLoginPage;
