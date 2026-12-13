import React from "react";
import PropTypes from "prop-types";
import { useState, useEffect, useCallback, useRef } from "react";

import { paths } from "src/routes/paths";
import { useRouter } from "src/routes/hooks";

import { SplashScreen } from "src/components/loading-screen";

import { useAuthContext } from "../hooks";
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

  const { authenticated, method, user, initialize } = useAuthContext();
  const postLoginPath = usePostLoginPath();

  const [checked, setChecked] = useState(false);
  const hydrateAttempted = useRef(false);

  const {
    currentOrganizationName,
    currentOrganizationDisplayName,
    isReady: isOrgReady,
  } = useOrganization();

  const check = useCallback(() => {
    const queryParams = new URLSearchParams(location.search);
    const sso_token =
      queryParams.get("sso_token") || queryParams.get("access_token");
    const refreshToken = queryParams.get("refresh_token");
    const isNewOAuthUser = queryParams.get("is_new_user") === "true";
    const returnTo = safeInAppPath(localStorage.getItem("redirectUrl"));

    if (!authenticated) {
      if (sso_token) {
        if (refreshToken) {
          localStorage.setItem("refreshToken", refreshToken);
        }
        localStorage.setItem("accessToken", sso_token);

        if (isNewOAuthUser) {
          localStorage.setItem("isNewOAuthSignup", "1");
          localStorage.setItem("isNewOAuthSignupAt", String(Date.now()));
        }
        // if (newOrg) {
        //   // redirect to onboarding page
        //   window.location.href = "/auth/jwt/setup-org";
        // } else {
        if (returnTo) {
          localStorage.setItem("initial-render", "done");
          localStorage.removeItem("redirectUrl");
          window.location.href = returnTo;
        } else {
          localStorage.removeItem("redirectUrl");
          window.location.href = window.location.pathname;
        }
        // }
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
  }, [authenticated, method, router, initialize]);

  useEffect(() => {
    check();
  }, [check]);

  // Handle initial-render redirect (get-started vs develop) — runs once
  // when user data first becomes available. The ad-platform signup
  // conversions for new OAuth/SSO users are disabled (see the imports above).
  useEffect(() => {
    // Skip redirect logic for standalone pages (e.g. MCP OAuth consent) and
    // the org-setup onboarding wizard so reloading on the org-name step does
    // not bounce owners to the dashboard before they submit their org name.
    // An invite link is followed as it is, also by someone who is in no
    // organization yet: joining from it is how they get one.
    const setupOrgPath = paths.auth?.jwt?.setup_org || "/auth/jwt/setup-org";
    const inviteJoinPrefix = paths.inviteJoinPrefix || "/invite/join/";
    if (
      window.location.pathname.startsWith("/mcp/") ||
      window.location.pathname.startsWith(inviteJoinPrefix) ||
      window.location.pathname === setupOrgPath
    ) {
      return;
    }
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

  // Keep the splash up through the redirect check instead of a blank frame.
  if (!checked) {
    return <SplashScreen />;
  }

  return <>{children}</>;
}

Container.propTypes = {
  children: PropTypes.node,
};
