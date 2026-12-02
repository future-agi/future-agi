import { Typography } from "@mui/material";
import React, { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ShowComponent } from "src/components/show";
import axiosInstance, { endpoints } from "src/utils/axios";

// The hand-off link carries a one-time code in its fragment (#code=...), which
// is exchanged here for the session's tokens. Tokens never appear in a URL.
// index.html moves the code to sessionStorage before any analytics script
// loads; the fragment is read only if that could not happen.
const readHandoffCode = () => {
  try {
    const stored = window.sessionStorage.getItem("sosHandoffCode");
    if (stored) {
      window.sessionStorage.removeItem("sosHandoffCode");
      return stored;
    }
  } catch {
    // Storage unavailable: fall back to the fragment.
  }
  return new URLSearchParams(window.location.hash.replace(/^#/, "")).get(
    "code",
  );
};

const SOSLoginPage = () => {
  const navigate = useNavigate();
  const [code] = useState(readHandoffCode);
  const [failed, setFailed] = useState(!code);
  const refreshTimeoutRef = useRef(null);

  useEffect(() => {
    if (!code) {
      return undefined;
    }
    // Drop the code from the address bar and history before it is used.
    window.history.replaceState(null, "", window.location.pathname);

    let cancelled = false;
    axiosInstance
      .post(endpoints.sos.exchange, { code })
      .then(({ data }) => {
        if (cancelled) return;
        if (!data?.access || !data?.refresh) {
          setFailed(true);
          return;
        }
        localStorage.setItem("sosMode", "true");
        localStorage.setItem("accessToken", data.access);
        localStorage.setItem("refreshToken", data.refresh);
        refreshTimeoutRef.current = setTimeout(() => {
          navigate("/dashboard/develop");
        }, 1000); // Small delay to show the loading message
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });

    return () => {
      cancelled = true;
      if (refreshTimeoutRef.current) {
        clearTimeout(refreshTimeoutRef.current);
      }
    };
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
        <ShowComponent condition={failed}>
          <Typography typography="m2">
            This support link has expired or was already used.
          </Typography>
        </ShowComponent>
        <ShowComponent condition={!failed}>
          <Typography typography="s1">
            Page will refresh automatically...
          </Typography>
        </ShowComponent>
      </div>
    </div>
  );
};

export default SOSLoginPage;
