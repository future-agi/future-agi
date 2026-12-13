import { Typography } from "@mui/material";
import React, { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { ShowComponent } from "src/components/show";
import { HOST_API } from "src/config-global";

const SOSLoginPage = () => {
  const [searchParams] = useSearchParams();
  const code = searchParams.get("code");
  const navigate = useNavigate();
  const refreshTimeoutRef = useRef(null);
  const redeemedRef = useRef(false);
  const [errorMessage, setErrorMessage] = useState("");
  const [ready, setReady] = useState(false);

  useEffect(() => {
    if (!code) {
      setErrorMessage("Missing SOS handoff code.");
      return undefined;
    }
    if (redeemedRef.current) {
      return undefined;
    }
    redeemedRef.current = true;

    let cancelled = false;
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
        if (cancelled) return;

        localStorage.setItem("sosMode", "true");
        localStorage.setItem("accessToken", data.access);
        if (data.refresh) {
          localStorage.setItem("refreshToken", data.refresh);
        } else {
          localStorage.removeItem("refreshToken");
        }
        if (typeof window !== "undefined" && window.history?.replaceState) {
          window.history.replaceState({}, "", "/sos");
        }
        setReady(true);
        refreshTimeoutRef.current = setTimeout(() => {
          navigate("/dashboard/develop");
        }, 1000);
      } catch (err) {
        if (!cancelled) {
          setErrorMessage(
            err?.message || "Could not redeem SOS handoff code.",
          );
        }
      }
    };

    redeemHandoff();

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
