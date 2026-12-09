import React from "react";
import PropTypes from "prop-types";
import { useState, useEffect, useCallback, useRef } from "react";
import axios from "axios";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { HOST_API } from "src/config-global";
import { paths } from "src/routes/paths";
import { useRouter } from "src/routes/hooks";

import { SplashScreen } from "src/components/loading-screen";

import { useAuthContext } from "../hooks";
import { useAuthRedirectParams } from "../auth-url-intake";
import { useOrganization } from "src/contexts/OrganizationContext";
// Ad-platform signup conversions are disabled; Google Analytics loads from
// src/utils/googleAnalytics.js. To restore them, uncomment these imports and
// the calls below (see src/utils/googleAds.js).
// import { trackSignupConversion } from "src/utils/googleAds";
// import { trackRedditSignup } from "src/utils/redditAds";
// import { trackTwitterSignup } from "src/utils/twitterAds";
import { ROLES } from "src/utils/rolePermissionMapping";
import { usePostLoginPath } from "src/hooks/useDeploymentMode";
import { safeInAppPath } from "src/utils/safeInAppPath";

// ----------------------------------------------------------------------

const loginPaths = {
  jwt: paths.auth.jwt.login,
};

// ----------------------------------------------------------------------

export default function AuthGuard({ children }) {
  const { loading } = useAuthContext();

  return <>{loading ? <SplashScreen /> : <Container> {children}</Container>}</>;
}

AuthGuard.propTypes = {
  children: PropTypes.node,
};

// ----------------------------------------------------------------------

function Container({ children }) {
  const router = useRouter();

  const { authenticated, method, user, initialize, logout } = useAuthContext();
  const postLoginPath = usePostLoginPath();

  const [checked, setChecked] = useState(false);
  const [handoffError, setHandoffError] = useState(null);
  const hydrateAttempted = useRef(false);
  const redeemAttempted = useRef(false);
  const redirectParams = useAuthRedirectParams();

  const {
    currentOrganizationName,
    currentOrganizationDisplayName,
    isReady: isOrgReady,
  } = useOrganization();

  const check = useCallback(() => {
    if (!authenticated) {
      const handoffCode = redirectParams.get("code");
      const handoffKind = redirectParams.get("kind");
      if (
        handoffCode &&
        (handoffKind === "sso" || handoffKind === "saml")
      ) {
        if (redeemAttempted.current) {
          return;
        }
        redeemAttempted.current = true;
        const isNewOAuthUser = redirectParams.get("is_new_user") === "true";
        const samlNextParam =
          handoffKind === "saml" ? redirectParams.get("next") : null;
        redirectParams.clear();
        try {
          const url = new URL(window.location.href);
          [
            "code",
            "kind",
            "state",
            "sso_token",
            "access_token",
            "refresh_token",
            "access",
            "refresh",
          ].forEach((k) => url.searchParams.delete(k));
          window.history.replaceState(
            window.history.state,
            "",
            url.pathname + url.search + url.hash,
          );
        } catch {
          // Ignore history.replaceState failures in restricted contexts.
        }
        axios
          .post(
            `${HOST_API}/accounts/handoff/redeem/`,
            { code: handoffCode, kind: handoffKind },
            {
              headers: { "Content-Type": "application/json" },
              withCredentials: true,
            },
          )
          .then((res) => {
            const access = res?.data?.access;
            const refresh = res?.data?.refresh;
            if (typeof access !== "string" || !access) {
              setHandoffError("refused");
              return;
            }
            if (typeof refresh === "string" && refresh) {
              localStorage.setItem("refreshToken", refresh);
            }
            localStorage.setItem("accessToken", access);
            if (isNewOAuthUser) {
              localStorage.setItem("isNewOAuthSignup", "1");
              localStorage.setItem("isNewOAuthSignupAt", String(Date.now()));
            }
            if (samlNextParam) {
              const safeNext = safeInAppPath(samlNextParam);
              if (safeNext) {
                sessionStorage.setItem("fai_saml_next", safeNext);
              }
            }
            const returnTo = safeInAppPath(localStorage.getItem("redirectUrl"));
            if (returnTo) {
              localStorage.setItem("initial-render", "done");
              localStorage.removeItem("redirectUrl");
              window.location.href = returnTo;
            } else {
              localStorage.removeItem("redirectUrl");
              window.location.href = window.location.pathname;
            }
          })
          .catch((err) => {
            setHandoffError(err?.response ? "refused" : "unreachable");
          });
        return;
      }

      if (redeemAttempted.current) {
        return;
      }

      const existingToken = localStorage.getItem("accessToken");
      if (existingToken && !hydrateAttempted.current) {
        hydrateAttempted.current = true;
        initialize();
        return;
      }

      const parameters = window.location.search;
      const searchParams = new URLSearchParams({
        returnTo: window.location.pathname + parameters,
      }).toString();

      const loginPath = loginPaths[method];

      const href = `${loginPath}?${searchParams}`;

      router.replace(href);
    } else {
      const storedSamlNext = sessionStorage.getItem("fai_saml_next");
      if (storedSamlNext !== null) {
        sessionStorage.removeItem("fai_saml_next");
        const samlNext = safeInAppPath(storedSamlNext);
        if (samlNext) {
          router.replace(samlNext);
          return;
        }
      }
      setChecked(true);
    }
  }, [authenticated, method, router, initialize, redirectParams]);

  useEffect(() => {
    check();
  }, [check]);

  // Handle initial-render redirect (get-started vs develop) — runs once
  // when user data first becomes available. The ad-platform signup
  // conversions for new OAuth/SSO users are disabled (see the imports above).
  useEffect(() => {
    // Skip redirect logic for standalone pages (e.g. MCP OAuth consent)
    if (window.location.pathname.startsWith("/mcp/")) return;
    if (!user) return;
    const isNewOAuthSignup = localStorage.getItem("isNewOAuthSignup") === "1";
    if (isNewOAuthSignup) {
      // Disabled ad-platform signup conversions:
      // const stampedAt = Number(localStorage.getItem("isNewOAuthSignupAt") || 0);
      // const fresh = Date.now() - stampedAt < 10 * 60 * 1000;
      // const provider = localStorage.getItem("signupProvider") || "oauth";
      // if (fresh && user?.email && user?.id && provider !== "email") {
      //   if (typeof window.gtag === "function") {
      //     trackSignupConversion({
      //       email: user.email,
      //       method: provider,
      //       userId: String(user.id),
      //     });
      //   }
      //   if (typeof window.rdt === "function") {
      //     trackRedditSignup({
      //       email: user.email,
      //       userId: String(user.id),
      //     });
      //   }
      //   trackTwitterSignup({
      //     email: user.email,
      //     method: provider,
      //     userId: String(user.id),
      //   });
      // }
      localStorage.removeItem("isNewOAuthSignup");
      localStorage.removeItem("isNewOAuthSignupAt");
    }

    // New user to platform (requires_org_setup) — redirect to org-setup flow.
    if (user?.requires_org_setup) {
      // Disabled ad-platform signup conversions for OAuth/SSO paths. The
      // provider defaults to "oauth" so SSO / deep-link / unknown paths are
      // counted; "email" is excluded because the register view handles it.
      // const provider = localStorage.getItem("signupProvider") || "oauth";
      // if (user?.email && user?.id && provider !== "email") {
      //   if (typeof window.gtag === "function") {
      //     trackSignupConversion({
      //       email: user.email,
      //       method: provider,
      //       userId: String(user.id),
      //     });
      //   }
      //   if (typeof window.rdt === "function") {
      //     trackRedditSignup({
      //       email: user.email,
      //       userId: String(user.id),
      //     });
      //   }
      //   trackTwitterSignup({
      //     email: user.email,
      //     method: provider,
      //     userId: String(user.id),
      //   });
      // }

      if (window.location.pathname !== paths.auth.jwt.org_removed) {
        router.replace(paths.auth.jwt.org_removed);
      }
      return;
    }

    // Onboarding not finished — let the setup-org effect below handle routing.
    if (!user?.onboarding_completed) return;

    const initial = localStorage.getItem("initial-render");

    if (initial !== "done") {
      // If user has an organization_role, they're already part of an org (invited or owner)
      // Skip onboarding and go straight to dashboard
      if (user?.organization_role) {
        router.replace(postLoginPath);
      } else {
        router.replace("/dashboard/get-started");
      }
      localStorage.setItem("initial-render", "done");
      localStorage.removeItem("redirectUrl");
    }
  }, [postLoginPath, user, router]);

  // Gate "no org → setup-org" redirect on isOrgReady to avoid false
  // redirects while org context is still hydrating.
  useEffect(() => {
    // Skip redirect logic for standalone pages (e.g. MCP OAuth consent)
    if (window.location.pathname.startsWith("/mcp/")) return;
    if (!user || !isOrgReady) return;
    if (user?.requires_org_setup) return;
    // Once onboarding is complete, users with an organization_role are fully
    // set up — leave them where they are.
    if (user?.organization_role && user?.onboarding_completed) return;
    if (user?.default_workspace_role === ROLES.WORKSPACE_VIEWER) return;
    let orgName = currentOrganizationName;
    if (!orgName || orgName.trim() === "") {
      orgName = currentOrganizationDisplayName;
    }

    if (!orgName || orgName.trim() === "" || !user?.onboarding_completed) {
      // if (window.location.pathname !== "/auth/jwt/setup-org") {
      //   router.replace("/auth/jwt/setup-org");
      // }
    }
  }, [
    user,
    isOrgReady,
    currentOrganizationName,
    currentOrganizationDisplayName,
    router,
  ]);

  if (handoffError) {
    return (
      <Box
        role="alert"
        sx={{
          minHeight: "100vh",
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          gap: 1.5,
          px: 2,
          textAlign: "center",
        }}
      >
        <Typography component="h1" typography="m1" color="text.primary">
          We couldn&apos;t finish signing you in
        </Typography>
        <Typography typography="s1" color="text.secondary" sx={{ maxWidth: 420 }}>
          {handoffError === "unreachable"
            ? "We couldn't reach FutureAGI to finish signing you in. Check your connection and sign in again."
            : "This sign-in attempt timed out or was already used. Sign in again to continue."}
        </Typography>
        <Button
          variant="contained"
          color="primary"
          onClick={async () => {
            try {
              await logout?.();
            } catch {
              // Ignore logout errors before navigating to login.
            }
            window.location.href = loginPaths[method];
          }}
        >
          Sign in again
        </Button>
      </Box>
    );
  }

  // Keep the splash up through the redirect check instead of a blank frame.
  if (!checked) {
    return <SplashScreen />;
  }

  return <>{children}</>;
}

Container.propTypes = {
  children: PropTypes.node,
};
